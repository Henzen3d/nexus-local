import asyncio
from dataclasses import dataclass, field
import json
import re
import time
import uuid
from typing import List, Dict, Any, Optional
from fastapi import WebSocket
from backend.database import get_db, check_and_deactivate_model
from backend.ranking.failover import FallbackRequirements, NoAvailableModelError
from backend.logging_config import get_logger
from backend.orchestration.artifacts import detect_artifacts, save_artifact
from backend.providers.registry import get_provider, get_model_name
from backend.fusion.judge_context import (
    FusionBudgetExceededError,
    JUDGE_BLOCK_MAX_CHARS,
    JUDGE_START_RATIO,
    JUDGE_TRUNCATION_MARK,
    blind_and_permute_proposals,
    build_budgeted_judge_messages,
    cap_judge_block,
    deduplicate_search_rows,
    fit_proposer_messages_for_model,
    prepare_proposer_messages,
    select_judge_evidence,
)
from backend.fusion.metrics import (
    FusionTurnMetrics,
    get_current_fusion_metrics,
    has_visible_public_text,
    reset_current_fusion_metrics,
    set_current_fusion_metrics,
)

logger = get_logger(__name__)

# ──────────────────────────────────────────────────────────────────────────
# Configuração
# ──────────────────────────────────────────────────────────────────────────

TIMEOUT_MODELO_PARALELO = 90  # segundos — evita que 1 modelo travado segure o Fusion inteiro
TIMEOUT_BUSCA_WEB = 20
TIMEOUT_DETECCAO_CLAIMS = 30  # segundos — a detecção de claims não pode atrasar demais o Juiz
TIMEOUT_JUIZ = 180  # segundos — evita que um Juiz travado segure o Fusion indefinidamente
TIMEOUT_REFINAR = 45  # segundos — refino pré-fan-out não pode travar o Fusion inteiro

# Flags experimentais (desligadas por padrão — F-08 / F-09)
FUSION_EXACT_CACHE_ENABLED = False
FUSION_TRIVIAL_SHORTCUT_ENABLED = False

_FUSION_TRIVIAL_GREETING_RE = re.compile(
    r"^(?:"
    r"oi|ol[aá]|bom\s+dia|boa\s+tarde|boa\s+noite|tudo\s+bem|como\s+vai|e\s+a[ií]|"
    r"obrigad[oa]|valeu|"
    r"hi|hello|hey|good\s+(?:morning|afternoon|evening)|thanks?|thank\s+you|"
    r"hola|buenos\s+d[ií]as|buenas\s+(?:tardes|noches)|gracias|muchas\s+gracias"
    r")[\s!.,]*$",
    re.IGNORECASE,
)

_FUSION_TEMPORAL_RE = re.compile(
    r"\b(?:hoje|agora|atual|atualmente|ontem|amanh[aã]|semana|m[eê]s|ano|recente|"
    r"[uú]ltim[oa]s?|cota[çc][aã]o|pre[çc]o|clima|tempo|placar|not[ií]cia|"
    r"today|now|current|currently|yesterday|tomorrow|latest|recent|price|weather|news|"
    r"hoy|ahora|actual|ayer|ma[nñ]ana|precio|clima|noticias|202[4-9])\b",
    re.IGNORECASE,
)


def is_fusion_trivial_greeting(
    prompt: str | None,
    history: list | None = None,
    *,
    active_project_id: str | None = None,
    memory_used: bool = False,
    attachment_ids: list[str] | None = None,
    web_search: bool = False,
    has_tools: bool = False,
    custom_instruction: str | None = None,
) -> bool:
    """Classificador estrito de saudações/agradecimentos puros no primeiro turno (F-09)."""
    if active_project_id or memory_used or attachment_ids or web_search or has_tools:
        return False
    if custom_instruction and str(custom_instruction).strip():
        return False
    if not prompt or not isinstance(prompt, str):
        return False

    p = prompt.strip()
    if not p or len(p) > 40 or "?" in p or any(ch.isdigit() for ch in p):
        return False

    if history:
        user_turns = [m for m in history if isinstance(m, dict) and m.get("role") == "user"]
        assistant_turns = [m for m in history if isinstance(m, dict) and m.get("role") == "assistant"]
        if len(user_turns) > 1 or assistant_turns:
            return False
        for m in history:
            if isinstance(m, dict) and isinstance(m.get("content"), list):
                if any(isinstance(part, dict) and part.get("type") == "image_url" for part in m["content"]):
                    return False

    return bool(_FUSION_TRIVIAL_GREETING_RE.match(p))


def _is_fusion_cache_eligible(
    *,
    user_id: str | None,
    bypass_cache: bool,
    grounding_enabled: bool,
    force_grounding: bool,
    web_search_used: bool,
    web_search_already_done: bool,
    attachment_ids: list[str] | None,
    history: list,
    prompt: str,
) -> bool:
    if not user_id or bypass_cache:
        return False
    if grounding_enabled or force_grounding or web_search_used or web_search_already_done:
        return False
    if attachment_ids:
        return False
    for m in history or []:
        if isinstance(m, dict) and isinstance(m.get("content"), list):
            if any(isinstance(part, dict) and part.get("type") == "image_url" for part in m["content"]):
                return False
    if _FUSION_TEMPORAL_RE.search(prompt or ""):
        return False
    return True


def _build_fusion_cache_payload(
    *,
    prompt: str,
    history: list,
    snapshot: "FusionRuntimeSnapshot",
    active_project_id: str | None,
    use_memory: bool,
    fallback_requirements: FallbackRequirements | None,
) -> dict[str, Any]:
    return {
        "v": 1,
        "judge_provider_id": snapshot.judge_provider_id,
        "judge_model_id": snapshot.judge_model_id,
        "judge_system_prompt": snapshot.judge_system_prompt,
        "panel": [
            (m.get("position", idx), m.get("provider_id"), m.get("model_id"))
            for idx, m in enumerate(snapshot.models)
        ],
        "prompt": prompt,
        "history": history,
        "active_project_id": active_project_id,
        "use_memory": bool(use_memory),
        "policy": getattr(fallback_requirements, "policy", None),
    }

SELF_CRITIQUE_SUFFIX = (
    "\n\n---\nApós responder normalmente, adicione uma linha final no formato:\n"
    "`[CONFIANCA: alta|media|baixa — motivo em poucas palavras]`\n"
    "Use 'baixa' se você não tem certeza de algum dado, número, nome ou fato específico citado."
)

# Regex tolerante para a marcação de auto-crítica dos proposers:
# aceita acentos, maiúsculas/minúsculas e separadores variados antes do motivo.
CONFIDENCE_RE = re.compile(
    r"\[\s*CONFIAN[ÇC]A\s*[:：]?\s*(alta|m[ée]dia|baixa)\s*(?:[—–\-|:]+\s*([^\]]*))?\]",
    re.IGNORECASE,
)


_REASONING_BLOCK_RE = re.compile(
    r"<(think|thinking|reasoning|analysis)\b[^>]*>[\s\S]*?</\1>",
    re.IGNORECASE,
)
_OPEN_REASONING_RE = re.compile(
    r"<(think|thinking|reasoning|analysis)\b[^>]*>[\s\S]*$",
    re.IGNORECASE,
)
_ORPHAN_SEPARATOR_RE = re.compile(r"^[\s\-—–_*`]+$")


def _extract_useful_text(text: str | None, *, strip_confidence: bool = False) -> str:
    """Remove blocos de raciocínio, marcadores de confiança e separadores vazios."""
    if not text:
        return ""
    cleaned = _REASONING_BLOCK_RE.sub("", str(text))
    cleaned = _OPEN_REASONING_RE.sub("", cleaned)
    if strip_confidence:
        cleaned = CONFIDENCE_RE.sub("", cleaned)
    cleaned = re.sub(r"\n[\s\-—–_*]+$", "", cleaned).strip()
    if not cleaned or _ORPHAN_SEPARATOR_RE.match(cleaned):
        return ""
    return cleaned


def _extrair_confianca(texto: str) -> tuple[str, Optional[str], Optional[str]]:
    """Extrai a última marcação [CONFIANCA: ...] da resposta de um proposer.

    Retorna (texto_limpo, nivel, motivo). O texto limpo não contém a marcação
    crua — ela é enviada ao frontend como campo estruturado (badge) e ao Juiz
    como anotação no cabeçalho do bloco da resposta."""
    matches = list(CONFIDENCE_RE.finditer(texto))
    if not matches:
        return texto.strip(), None, None

    m = matches[-1]
    nivel = m.group(1).lower()
    nivel = "media" if nivel.startswith("m") else nivel
    motivo = (m.group(2) or "").strip() or None

    texto_limpo = CONFIDENCE_RE.sub("", texto).strip()
    # Remove um eventual separador horizontal órfão no fim (ex.: "---")
    texto_limpo = re.sub(r"\n[\s\-—–_*]+$", "", texto_limpo).strip()
    return texto_limpo, nivel, motivo


JUDGE_SYSTEM_PROMPT_DEFAULT = """Você é o Agente Juiz e Consolidador do NexusLocal.

Você vai receber a pergunta original do usuário, as respostas de N modelos diferentes, e \
possivelmente resultados de busca web verificando fatos específicos.

Siga este processo de raciocínio internamente, mas NÃO exponha essas etapas na resposta final \
(a resposta final deve ir direto ao ponto, como se você tivesse respondido sozinho):

1. EXTRAÇÃO: para cada resposta, identifique os pontos fortes e específicos que ela traz \
   (dados, exemplos, raciocínios, ângulos) — não trate as respostas como blocos monolíticos.
2. RECONCILIAÇÃO: onde as respostas divergem entre si em fatos, números ou conclusões, decida \
   qual versão é mais provável correta. Priorize:
   a) resultados de busca web fornecidos (se houver e forem relevantes ao conflito),
   b) respostas marcadas com [CONFIANCA: alta] sobre as marcadas [CONFIANCA: baixa],
   c) consenso entre múltiplos modelos independentes sobre a posição isolada de um só.
   Se não for possível resolver a divergência com confiança, sinalize a incerteza na resposta \
   final em vez de inventar uma resposta única falsamente confiante.
3. SÍNTESE: escreva a resposta final unificada, clara e completa, incorporando o melhor de \
   cada fonte e as correções da etapa de reconciliação. Não mencione que está consolidando \
   respostas de outros modelos, nem cite "[CONFIANCA: ...]" na resposta final — isso é só \
   para seu raciocínio interno.

Retorne apenas a resposta final em Markdown, direto ao usuário."""


def judge_timeout_action(full_response: str) -> str:
    return "persist" if _extract_useful_text(full_response, strip_confidence=True) else "error"


@dataclass
class FusionTurnResult:
    """Resultado explícito de um turno Fusion devolvido ao chamador."""

    outcome: str  # success | partial_timeout | error | empty | timeout | cancelled
    reason: str
    message_id: Optional[str] = None
    public_text: str = ""
    judge_model_id: Optional[str] = None
    judge_provider_id: Optional[str] = None
    sources: list[dict[str, Any]] = field(default_factory=list)
    positions: list[dict[str, Any]] = field(default_factory=list)
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    error_message: Optional[str] = None
    is_partial: bool = False


@dataclass
class FusionRuntimeSnapshot:
    """Fotografia indivisível de configuração e painel paralelo do Fusion para um turno."""

    judge_provider_id: str
    judge_model_id: str
    judge_system_prompt: str
    enabled: bool
    grounding_enabled: bool
    models: list[dict[str, Any]] = field(default_factory=list)
    has_config_row: bool = False
    is_valid: bool = True
    error_reason: Optional[str] = None
    error_message: Optional[str] = None


async def _validate_snapshot_pairs(db: Any, snapshot: FusionRuntimeSnapshot) -> Optional[tuple[str, str]]:
    """Valida pares provedor/modelo contra a tabela ``models`` quando disponível."""
    try:
        async with db.execute("SELECT COUNT(*) FROM models") as cur:
            cnt_row = await cur.fetchone()
        if not cnt_row or not cnt_row[0]:
            return None
    except Exception:
        return None

    try:
        async with db.execute(
            "SELECT 1 FROM models WHERE id = ? AND provider_id = ?",
            (snapshot.judge_model_id, snapshot.judge_provider_id),
        ) as cur:
            if await cur.fetchone() is None:
                return (
                    "fusion_invalid_config",
                    "Modelo Juiz configurado não corresponde a um par provedor/modelo válido.",
                )
        for m in snapshot.models:
            async with db.execute(
                "SELECT 1 FROM models WHERE id = ? AND provider_id = ?",
                (m["model_id"], m["provider_id"]),
            ) as cur:
                if await cur.fetchone() is None:
                    pos = m.get("position", 0)
                    return (
                        "fusion_invalid_config",
                        f"Posição {pos} do Fusion possui par provedor/modelo inválido.",
                    )
    except Exception:
        return None
    return None


async def load_fusion_runtime_snapshot(
    db: Any,
    *,
    validate_pairs: bool = False,
) -> FusionRuntimeSnapshot:
    """Lê Juiz, flag ``enabled``, grounding e lista ordenada em uma única fotografia SQLite."""
    started_tx = False
    try:
        if not getattr(db, "in_transaction", False):
            await db.execute("BEGIN")
            started_tx = True
    except Exception:
        started_tx = False

    try:
        async with db.execute(
            "SELECT id, provider_id, model_id, position FROM fusion_models ORDER BY position, id"
        ) as cur:
            modelos_rows = await cur.fetchall()

        async with db.execute(
            "SELECT judge_provider_id, judge_model_id, judge_system_prompt, enabled, grounding_enabled "
            "FROM fusion_config WHERE id = 1"
        ) as cur:
            juiz_row = await cur.fetchone()
    finally:
        if started_tx:
            try:
                await db.commit()
            except Exception:
                pass

    modelos = [
        {"id": r[0], "provider_id": r[1], "model_id": r[2], "position": r[3]}
        for r in (modelos_rows or [])
    ]

    if juiz_row:
        # Suporta tanto 5 colunas (padrão) quanto 4 colunas (mocks legados sem enabled)
        if len(juiz_row) >= 5:
            j_prov, j_mod, j_prompt, enabled_val, grounding_val = juiz_row[:5]
            enabled = bool(enabled_val) if enabled_val is not None else True
        else:
            j_prov, j_mod, j_prompt, grounding_val = juiz_row[:4]
            enabled = True
        snapshot = FusionRuntimeSnapshot(
            judge_provider_id=(j_prov or "").strip(),
            judge_model_id=(j_mod or "").strip(),
            judge_system_prompt=j_prompt or JUDGE_SYSTEM_PROMPT_DEFAULT,
            enabled=enabled,
            grounding_enabled=True if grounding_val is None else bool(grounding_val),
            models=modelos,
            has_config_row=True,
        )
    else:
        snapshot = FusionRuntimeSnapshot(
            judge_provider_id="",
            judge_model_id="",
            judge_system_prompt=JUDGE_SYSTEM_PROMPT_DEFAULT,
            enabled=True,
            grounding_enabled=True,
            models=modelos,
            has_config_row=False,
        )

    if not snapshot.enabled:
        snapshot.is_valid = False
        snapshot.error_reason = "fusion_disabled"
        snapshot.error_message = "O modo Fusion está desativado nas configurações."
        return snapshot

    if not snapshot.models:
        snapshot.is_valid = False
        snapshot.error_reason = "fusion_unconfigured"
        snapshot.error_message = "Nenhum modelo paralelo configurado para o Fusion."
        return snapshot

    if not snapshot.has_config_row or not snapshot.judge_provider_id or not snapshot.judge_model_id:
        snapshot.is_valid = False
        snapshot.error_reason = "fusion_unconfigured"
        snapshot.error_message = "Modelo Juiz não configurado."
        return snapshot

    seen_providers: set[str] = set()
    for m in snapshot.models:
        pid = (m.get("provider_id") or "").strip()
        mid = (m.get("model_id") or "").strip()
        if not pid or not mid:
            snapshot.is_valid = False
            snapshot.error_reason = "fusion_invalid_config"
            snapshot.error_message = f"Posição {m.get('position', 0)} do Fusion está incompleta."
            return snapshot
        if pid in seen_providers:
            snapshot.is_valid = False
            snapshot.error_reason = "fusion_invalid_config"
            snapshot.error_message = "Configuração do Fusion inválida: provedores duplicados no painel."
            return snapshot
        seen_providers.add(pid)

    if validate_pairs:
        pair_err = await _validate_snapshot_pairs(db, snapshot)
        if pair_err is not None:
            snapshot.is_valid = False
            snapshot.error_reason, snapshot.error_message = pair_err
            return snapshot

    return snapshot


def _classify_fusion_error(
    exc: Exception,
    provider_id: str,
    *,
    has_yielded: bool = False,
) -> tuple[dict[str, Any], Optional[int]]:
    """Classifica exceções do Fusion usando a taxonomia unificada sem expor segredos."""
    from backend.ranking.classifier import classify_failure, extract_structured_error

    structured = extract_structured_error(exc)
    http_status = structured.get("status_code")
    classification = classify_failure(
        provider=provider_id or "",
        http_status=http_status,
        body=str(exc or ""),
        tokens_emitted=1 if has_yielded else 0,
        stage="mid_stream" if has_yielded else "pre_stream",
    )
    return classification, http_status


async def _record_fusion_failure(
    model_id: str,
    provider_id: str,
    exc: Exception,
    *,
    api_key: str | None = None,
    has_yielded: bool = False,
) -> tuple[dict[str, Any], Optional[int]]:
    """Persiste efeitos de falha (saúde, quarentena, cooldown ou desativação) para o modelo efetivo."""
    classification, http_status = _classify_fusion_error(exc, provider_id, has_yielded=has_yielded)
    outcome = classification["outcome"]
    reason = classification.get("reason") or "provider_error"
    cooldown = classification.get("cooldown") or 0
    stage = "mid_stream" if has_yielded else "pre_stream"

    try:
        from backend.ranking.health_registry import health_registry
        health_registry.record_failure(model_id, provider_id, outcome, stage=stage)
    except Exception:
        pass

    conn = None
    try:
        conn = await get_db()
        if outcome in ("QUOTA_402", "AUTH_401_403") or reason in ("quota_exhausted", "auth_failure"):
            from backend.ranking.quota import quarantine_credential, mark_model_exhausted
            is_auth = outcome == "AUTH_401_403" or reason == "auth_failure"
            await quarantine_credential(
                provider_id,
                api_key,
                conn,
                duration_seconds=cooldown or (86400 if is_auth else 3600),
                reason="auth_failure" if is_auth else "quota_exhausted",
            )
            if is_auth:
                await check_and_deactivate_model(model_id, str(exc), db=conn, diagnostic_safe=True)
            else:
                await mark_model_exhausted(model_id, conn, retry_after=cooldown or 3600, error_msg="quota_exhausted")
        elif outcome == "RATE_LIMIT_429" or reason == "rate_limit":
            from backend.ranking.token_bucket import token_bucket_manager
            from backend.ranking.quota import mark_model_exhausted
            await token_bucket_manager.on_rate_limit(provider_id)
            retry_after = getattr(exc, "retry_after", None) or cooldown or 60
            await mark_model_exhausted(model_id, conn, retry_after=retry_after, error_msg="HTTP 429 rate limit")
        elif outcome == "MODEL_UNAVAILABLE" or reason == "model_unavailable":
            from backend.ranking.quota import mark_model_exhausted
            await mark_model_exhausted(model_id, conn, retry_after=cooldown or 300, error_msg="model_unavailable")
        else:
            await check_and_deactivate_model(model_id, str(exc), db=conn, diagnostic_safe=True)
    except Exception:
        try:
            await check_and_deactivate_model(model_id, str(exc), diagnostic_safe=True)
        except Exception:
            pass
    finally:
        if conn is not None:
            try:
                await conn.close()
            except Exception:
                pass

    return classification, http_status


async def _record_fusion_success(model_id: str, provider_id: str) -> None:
    """Registra sucesso no HealthRegistry, zera erros e contabiliza uso em ``record_request``."""
    try:
        from backend.ranking.health_registry import health_registry
        health_registry.record_success(model_id, provider_id)
    except Exception:
        pass
    conn = None
    try:
        from backend.ranking.quota import mark_model_success
        from backend.ranking.quota_tracker import record_request
        conn = await get_db()
        await mark_model_success(model_id, conn)
        try:
            await conn.execute(
                "INSERT OR IGNORE INTO model_quota_status "
                "(model_id, status, consecutive_errors, current_minute_count, current_day_count) "
                "VALUES (?, 'available', 0, 0, 0)",
                (model_id,),
            )
            await record_request(model_id, conn)
        except Exception:
            pass
    except Exception:
        pass
    finally:
        if conn is not None:
            try:
                await conn.close()
            except Exception:
                pass


async def _check_judge_eligibility(
    conn: Any,
    judge_model_id: str,
    judge_provider_id: str,
    user_id: Optional[str],
) -> tuple[bool, Optional[str], Optional[int]]:
    """Verifica elegibilidade e credencial do Juiz fixo sem usar failover."""
    try:
        from backend.ranking.eligibility import check_candidate_eligibility
        elig = await check_candidate_eligibility(
            model_id=judge_model_id,
            provider_id=judge_provider_id,
            db=conn,
            user_id=user_id,
        )
        if not elig and elig.reason != "candidate_not_found":
            retry_after_s: Optional[int] = None
            try:
                async with conn.execute(
                    "SELECT estimated_reset_at FROM model_quota_status WHERE model_id = ?",
                    (judge_model_id,),
                ) as cur:
                    row = await cur.fetchone()
                if row and row[0]:
                    import datetime as _dt
                    reset_dt = _dt.datetime.fromisoformat(str(row[0]))
                    if reset_dt.tzinfo is None:
                        reset_dt = reset_dt.replace(tzinfo=_dt.timezone.utc)
                    delta = int((reset_dt - _dt.datetime.now(_dt.timezone.utc)).total_seconds())
                    if delta > 0:
                        retry_after_s = delta
            except Exception:
                pass
            return False, elig.reason or "judge_ineligible", retry_after_s
    except Exception:
        pass
    return True, None, None


async def _acquire_generation_gate(
    provider_id: str,
    model_id: str,
    *,
    reserve_for_judge_provider: Optional[str] = None,
) -> tuple[bool, Optional[str]]:
    """Consome token preventivo de RPM e adquire slot de admissão (nunca altera saúde local)."""
    from backend.ranking.admission import admission_controller
    from backend.ranking.token_bucket import token_bucket_manager

    min_reserve = 1.0 if (reserve_for_judge_provider and provider_id == reserve_for_judge_provider) else 0.0
    allowed = await token_bucket_manager.consume_token_with_reserve(
        provider_id, min_remaining_after=min_reserve
    )
    if not allowed:
        return False, "judge_quota_reserved" if min_reserve > 0 else "rate_limit_preventive"

    if not admission_controller.acquire(model_id, provider_id):
        return False, "admission_concurrency_saturated"
    return True, None


def _release_generation_gate(provider_id: str, model_id: str, acquired: bool) -> None:
    if not acquired:
        return
    try:
        from backend.ranking.admission import admission_controller
        admission_controller.release(model_id, provider_id)
    except Exception:
        pass


async def _detectar_claims_verificaveis(
    provider_juiz, judge_model_name: str, pergunta: str, respostas_validas: list
) -> list[str]:
    """Pede ao próprio Juiz que identifique até 3 afirmações factuais checáveis
    que, se erradas, mudariam a resposta. Retorna lista de queries de busca (pode ser vazia)."""

    blocos = "\n\n".join(
        f"--- {r.get('blind_label') or r['model_id']} ---\n{select_judge_evidence(r.get('response'), limit=1500)}"
        for r in respostas_validas
    )
    prompt_deteccao = f"""Pergunta do usuário: "{pergunta}"

Respostas dos modelos:
{blocos}

Liste até 3 afirmações factuais VERIFICÁVEIS (datas, números, nomes, eventos, versões de \
produto, status atual de algo) presentes nas respostas acima que, se estiverem erradas, \
mudariam a qualidade da resposta final. Ignore opiniões, criatividade ou raciocínio subjetivo.

Se não houver nenhuma afirmação que valha a pena verificar (pergunta puramente criativa, \
opinativa, ou os modelos concordam claramente), responda apenas: NENHUMA

Caso contrário, responda SOMENTE com uma lista em formato JSON de strings, cada uma sendo uma \
query de busca curta e direta para verificar o fato. Exemplo:
["versão atual do FastAPI 2026", "quando foi lançado o modelo X"]"""

    metrics = get_current_fusion_metrics()
    j_model_id = (metrics.judge_model_id if metrics else None) or judge_model_name
    j_provider_id = (metrics.judge_provider_id if metrics else None) or ""
    gate_ok, gate_reason = await _acquire_generation_gate(
        j_provider_id,
        j_model_id,
        reserve_for_judge_provider=j_provider_id or None,
    )
    if not gate_ok:
        if metrics is not None:
            rej = metrics.start_attempt(
                role="claim_detector",
                logical_attempt=1,
                original_model_id=j_model_id,
                effective_model_id=judge_model_name,
                provider_id=j_provider_id,
                dispatched_to_provider=False,
            )
            metrics.finish_attempt(rej, outcome="rejected_local", reason=gate_reason)
            setattr(metrics, "grounding_unavailable_reason", gate_reason)
        return []

    attempt_metric = (
        metrics.start_attempt(
            role="claim_detector",
            logical_attempt=1,
            original_model_id=j_model_id,
            effective_model_id=judge_model_name,
            provider_id=j_provider_id,
        )
        if metrics is not None
        else None
    )
    has_yielded = False
    try:
        resposta = ""
        async for token in provider_juiz.stream_chat(
            model=judge_model_name,
            messages=[{"role": "user", "content": prompt_deteccao}],
            max_tokens=256,
        ):
            if str(token):
                has_yielded = True
                if metrics is not None and attempt_metric is not None:
                    metrics.mark_attempt_first_chunk(attempt_metric)
            resposta += str(token)

        resposta = resposta.strip()
        if j_model_id and j_provider_id:
            await _record_fusion_success(j_model_id, j_provider_id)
        if metrics is not None and attempt_metric is not None:
            metrics.finish_attempt(
                attempt_metric,
                outcome="success" if resposta else "empty",
                provider=provider_juiz,
            )
        if resposta.upper().startswith("NENHUMA"):
            return []

        # tolera o modelo devolver texto ao redor do JSON
        start, end = resposta.find("["), resposta.rfind("]")
        if start == -1 or end == -1:
            return []
        queries = json.loads(resposta[start:end + 1])
        return [q for q in queries if isinstance(q, str) and q.strip()][:3]
    except asyncio.CancelledError:
        if metrics is not None and attempt_metric is not None:
            metrics.finish_attempt(attempt_metric, outcome="cancelled", reason="cancelled_or_timeout", provider=provider_juiz)
        raise
    except Exception as exc:
        classification, http_status = await _record_fusion_failure(
            j_model_id,
            j_provider_id,
            exc,
            api_key=getattr(provider_juiz, "api_key", None),
            has_yielded=has_yielded,
        )
        err_reason = classification.get("reason") or classification.get("outcome") or "claim_detector_error"
        if metrics is not None and attempt_metric is not None:
            metrics.finish_attempt(
                attempt_metric,
                outcome="error",
                reason=err_reason,
                http_status=http_status,
                provider=provider_juiz,
            )
            setattr(metrics, "grounding_unavailable_reason", err_reason)
        logger.warning("fusion grounding: erro ao detectar claims (%s)", err_reason)
        return []
    finally:
        _release_generation_gate(j_provider_id, j_model_id, gate_ok)


async def _refinar_pergunta(
    provider_juiz, judge_model_name: str, prompt: str, history: list
) -> str:
    """Refina a pergunta do usuário para remover ambiguidades antes do fan-out."""
    
    system_prompt = (
        "Você é um refinador de prompts. Seu objetivo é pegar a pergunta do usuário e reescrevê-la para que fique cristalina, "
        "resolvendo ambiguidades e completando referências implícitas (como 'ele', 'isso', 'anterior') com base no histórico da conversa.\n\n"
        "REGRAS:\n"
        "1. Clarifique sem prescrever: deixe explícito O QUE o usuário quer, mas NÃO prescreva COMO responder. Preserve a abertura para diferentes abordagens.\n"
        "2. EXTREMAMENTE IMPORTANTE: Só altere a pergunta se houver uma ambiguidade REAL dependente do histórico (ex: uso de pronomes ou continuidade de assunto). "
        "Se a pergunta já é compreensível e auto-contida, você DEVE retornar EXATAMENTE o texto original. Não tente 'melhorar', reescrever datas relativas ou adicionar colchetes didáticos à pergunta.\n"
        "3. Retorne APENAS o texto da pergunta refinada (ou original), sem comentários, aspas extras, ou explicações."
    )
    
    # Só o histórico recente — evita prompt enorme (ex.: system de projeto) no refinador
    hist_curto = []
    for m in history:
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        if role not in ("user", "assistant"):
            continue
        content = m.get("content")
        if isinstance(content, list):
            text_parts = [
                str(p.get("text", "")) for p in content if isinstance(p, dict) and p.get("type") == "text"
            ]
            content = "\n".join(text_parts)
        if not isinstance(content, str) or not content.strip():
            continue
        # Cap por mensagem para não estourar free-tier no refine
        hist_curto.append({"role": role, "content": content[:2000]})
    hist_curto = hist_curto[-6:]

    mensagens = [{"role": "system", "content": system_prompt}] + hist_curto
    if not any(m.get("role") == "user" for m in hist_curto):
        mensagens.append({"role": "user", "content": prompt[:4000]})

    metrics = get_current_fusion_metrics()
    j_model_id = (metrics.judge_model_id if metrics else None) or judge_model_name
    j_provider_id = (metrics.judge_provider_id if metrics else None) or ""
    gate_ok, gate_reason = await _acquire_generation_gate(
        j_provider_id,
        j_model_id,
        reserve_for_judge_provider=j_provider_id or None,
    )
    if not gate_ok:
        if metrics is not None:
            rej = metrics.start_attempt(
                role="refine",
                logical_attempt=1,
                original_model_id=j_model_id,
                effective_model_id=judge_model_name,
                provider_id=j_provider_id,
                dispatched_to_provider=False,
            )
            metrics.finish_attempt(rej, outcome="rejected_local", reason=gate_reason)
        return prompt

    attempt_metric = (
        metrics.start_attempt(
            role="refine",
            logical_attempt=1,
            original_model_id=j_model_id,
            effective_model_id=judge_model_name,
            provider_id=j_provider_id,
        )
        if metrics is not None
        else None
    )
    has_yielded = False
    try:
        async def _stream_refine() -> str:
            nonlocal has_yielded
            resposta = ""
            async for token in provider_juiz.stream_chat(
                model=judge_model_name,
                messages=mensagens,
            ):
                if str(token):
                    has_yielded = True
                    if metrics is not None and attempt_metric is not None:
                        metrics.mark_attempt_first_chunk(attempt_metric)
                resposta += str(token)
            return resposta

        resposta = await asyncio.wait_for(_stream_refine(), timeout=TIMEOUT_REFINAR)
        resposta_limpa = resposta.strip()
        if j_model_id and j_provider_id:
            await _record_fusion_success(j_model_id, j_provider_id)
        if metrics is not None and attempt_metric is not None:
            metrics.finish_attempt(
                attempt_metric,
                outcome="success" if resposta_limpa else "empty",
                provider=provider_juiz,
            )

        # Se a IA encapsular com aspas, removemos
        if resposta_limpa.startswith('"') and resposta_limpa.endswith('"'):
            resposta_limpa = resposta_limpa[1:-1].strip()

        # Refino vazio ou absurdamente longo → fallback
        if not resposta_limpa or len(resposta_limpa) > max(len(prompt) * 4, 4000):
            return prompt

        return resposta_limpa
    except asyncio.CancelledError:
        if metrics is not None and attempt_metric is not None:
            metrics.finish_attempt(attempt_metric, outcome="cancelled", reason="cancelled", provider=provider_juiz)
        raise
    except asyncio.TimeoutError:
        if metrics is not None and attempt_metric is not None:
            metrics.finish_attempt(attempt_metric, outcome="timeout", reason="timeout", provider=provider_juiz)
        logger.warning("fusion refinement: timeout após %ss — usando pergunta original", TIMEOUT_REFINAR)
        return prompt
    except Exception as exc:
        classification, http_status = await _record_fusion_failure(
            j_model_id,
            j_provider_id,
            exc,
            api_key=getattr(provider_juiz, "api_key", None),
            has_yielded=has_yielded,
        )
        if metrics is not None and attempt_metric is not None:
            metrics.finish_attempt(
                attempt_metric,
                outcome="error",
                reason=classification.get("reason") or classification.get("outcome") or "refine_error",
                http_status=http_status,
                provider=provider_juiz,
            )
        logger.warning("fusion refinement: erro ao refinar pergunta (%s)", classification.get("reason"))
        return prompt
    finally:
        _release_generation_gate(j_provider_id, j_model_id, gate_ok)


def _detect_prompt_language(prompt: str) -> str | None:
    """Detecta o idioma provável do prompt para evitar falsos positivos cross-language."""
    text = prompt or ""
    if re.search(r"[\u3040-\u30ff\u4e00-\u9fff]", text):
        return "ja"
    if re.search(r"[\uac00-\ud7af]", text):
        return "ko"

    scores = {
        "pt": len(re.findall(
            r"\b(?:qual|quais|como|onde|quando|porque|por\s+que|quem|altura|portas|não|você|vocês|está|são|dos|das|delas?|deles?|isso|isto|aquilo|disso|disto|daquilo|nisso|nisto|naquilo|nelas?|neles?)\b|[ãõç]",
            text, re.IGNORECASE,
        )),
        "es": len(re.findall(
            r"\b(?:cuál|cuáles|qué|cómo|dónde|cuándo|quién|altura|puertas|esto|eso|aquello|está|son|las|los|una|unos|unas|del|para|con|sobre)\b|[¿¡ñáéíóúü]",
            text, re.IGNORECASE,
        )),
        "fr": len(re.findall(
            r"\b(?:quelle|quel|quels|quelles|est-il|qu'en|cela|ceci|ça|avec|pour|dans|hauteur|portes|des|une|les|est)\b|[àâêèéîôûùç]",
            text, re.IGNORECASE,
        )),
        "de": len(re.findall(
            r"\b(?:wie|was|wer|wo|wann|warum|welche|welcher|welches|sind|ist|hoch|türen|nicht|ich|wir|ein|eine|der|die|das|dies|es)\b|[äöüß]",
            text, re.IGNORECASE,
        )),
        "en": len(re.findall(
            r"\b(?:what|which|how|where|when|why|who|is|are|was|were|the|this|that|these|those|about|doors|height|of|for|with)\b",
            text, re.IGNORECASE,
        )),
    }
    best_lang, best_score = max(scores.items(), key=lambda item: item[1])
    return best_lang if best_score > 0 else None


def _precisa_refinar(prompt: str, history: list) -> bool:
    """Heurística rápida: só aciona o refinador se houver sinais de ambiguidade.
    Suporta todas as línguas de tradução ativa no sistema (PT, EN, ES, FR, DE, JA, KO)."""
    # Primeira mensagem da conversa — não há contexto anterior para desambiguar
    user_msgs = [m for m in history if isinstance(m, dict) and m.get("role") == "user"]
    if len(user_msgs) <= 1:
        return False

    lang = _detect_prompt_language(prompt)

    patterns_by_lang = {
        "pt": (
            r"isso|isto|disso|disto|nisso|nisto|ele[s]?|ela[s]?|del[ea]s?|nel[ea]s?|"
            r"anterior|acima|aquilo|daquilo|naquilo|o mesmo|a mesma|o que disse|como mencionei|"
            r"continue|continua|e quanto|sobre aquilo|nesse caso|desse jeito|esse tema|essa questão|do que falamos"
        ),
        "en": (
            r"this|that|it|he|she|they|him|her|them|above|former|latter|aforesaid|same|"
            r"continue|go on|what about|about that|in this case|in that case|what I said|as I mentioned"
        ),
        "es": (
            r"esto|eso|aquello|él|ella|ellos|ellas|anterior|arriba|lo mismo|la misma|"
            r"continua|continúa|qué hay de|sobre eso|en este caso|en ese caso|lo que dije|como mencioné"
        ),
        "fr": (
            r"ceci|cela|ça|il|elle|ils|elles|lui|leur|précédent|ci-dessus|"
            r"continuer|qu'en est-il|à ce sujet|dans ce cas|ce que j'ai dit|comme mentionné"
        ),
        "de": (
            r"dies|das|es|er|sie|ihm|ihn|ihnen|vorherige|oben|"
            r"weiter|weitergehen|was ist mit|darüber|in diesem Fall|was ich gesagt habe|wie erwähnt"
        ),
    }

    if lang in patterns_by_lang:
        if re.search(r"\b(" + patterns_by_lang[lang] + r")\b", prompt, re.IGNORECASE):
            return True
    elif lang not in ("ja", "ko"):
        # Fallback neutro quando o idioma não foi identificado: evita artigos curtos ambíguos (das, es, le, la, les)
        safe_western = [
            patterns_by_lang["pt"],
            patterns_by_lang["en"],
            patterns_by_lang["es"],
            patterns_by_lang["fr"],
            r"dies|ihm|ihn|ihnen|vorherige|weiter|weitergehen|was ist mit|darüber|in diesem Fall|was ich gesagt habe|wie erwähnt",
        ]
        if re.search(r"\b(" + "|".join(safe_western) + r")\b", prompt, re.IGNORECASE):
            return True

    # Padrões para línguas sem limite de palavra (Japonês, Coreano)
    patterns_asian = [
        # Japanese (これ, それ, あれ, 彼, 彼女, 前の, 続き, 続けて, さっき)
        r"これ|それ|あれ|彼|彼女|前の|続き|続けて|さっき",
        # Korean (이것, 그것, 저것, 그, 그녀, 이전, 계속, 아까, 앞서)
        r"이것|그것|저것|그|그녀|이전|계속|아까|앞서",
    ]
    combined_asian = "|".join(patterns_asian)
    if re.search(combined_asian, prompt):
        return True

    return False


async def _buscar_web(query: str, search_config: dict) -> list[dict]:
    """Coleta resultados para uma lista de citações compartilhada pelo turno."""
    try:
        from backend.web_search import resolve_and_execute_search
        from backend.database import get_db
        
        db = await get_db()
        try:
            return await asyncio.wait_for(
                resolve_and_execute_search(query, db, search_config),
                timeout=TIMEOUT_BUSCA_WEB
            )
        finally:
            await db.close()
    except Exception as exc:
        logger.warning("fusion grounding: busca falhou (%s)", type(exc).__name__)
        return []


async def _persist_fusion_assistant_message(
    db,
    *,
    assistant_msg_id: str,
    conversation_id: str,
    full_response: str,
    judge_model_id: str | None,
    judge_provider_id: str | None,
    fusion_metadata_json: str | None,
    turn_status: str | None,
    use_memory: bool,
    memory_used_json: str | None = None,
    project_sources_json: str | None = None,
) -> None:
    """Grava a resposta final do Fusion preservando a elegibilidade de memória.

    A cadeia de fallback existe para esquemas sem colunas opcionais; em nenhum
    degrau a linha pode cair no padrão elegível (1) quando o turno foi aceito com
    memória desligada. O degrau mínimo grava conteúdo e ``memory_eligible`` na
    mesma operação — se o banco rejeitar, a exceção sobe para o tratamento de
    erro do turno (nada é persistido como elegível). A coluna é criada somente
    pela migração incremental do ``init_db()``.

    ``memory_used_json``/``project_sources_json`` (etapa 03) registram o
    snapshot do que entrou no contexto final autorizado deste turno, para o
    painel de proveniência funcionar no Fusion como no chat comum.
    """
    eligible = 1 if use_memory else 0
    try:
        await db.execute(
            """INSERT INTO messages (id, conversation_id, role, content, model_id, provider, fusion_metadata, turn_status, memory_used_json, project_sources_json, memory_eligible)
               VALUES (?, ?, 'assistant', ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO NOTHING""",
            (
                assistant_msg_id,
                conversation_id,
                full_response,
                judge_model_id,
                judge_provider_id,
                fusion_metadata_json,
                turn_status,
                memory_used_json,
                project_sources_json,
                eligible,
            ),
        )
        return
    except Exception:
        pass
    try:
        await db.execute(
            """INSERT INTO messages (id, conversation_id, role, content, model_id, provider, fusion_metadata, turn_status, memory_used_json, memory_eligible)
               VALUES (?, ?, 'assistant', ?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO NOTHING""",
            (
                assistant_msg_id,
                conversation_id,
                full_response,
                judge_model_id,
                judge_provider_id,
                fusion_metadata_json,
                turn_status,
                memory_used_json,
                eligible,
            ),
        )
        return
    except Exception:
        pass
    try:
        await db.execute(
            """INSERT INTO messages (id, conversation_id, role, content, model_id, provider, fusion_metadata, turn_status, memory_eligible)
               VALUES (?, ?, 'assistant', ?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO NOTHING""",
            (
                assistant_msg_id,
                conversation_id,
                full_response,
                judge_model_id,
                judge_provider_id,
                fusion_metadata_json,
                turn_status,
                eligible,
            ),
        )
        return
    except Exception:
        pass
    try:
        await db.execute(
            """INSERT INTO messages (id, conversation_id, role, content, model_id, fusion_metadata, memory_eligible)
               VALUES (?, ?, 'assistant', ?, ?, ?, ?) ON CONFLICT(id) DO NOTHING""",
            (
                assistant_msg_id,
                conversation_id,
                full_response,
                judge_model_id,
                fusion_metadata_json,
                eligible,
            ),
        )
        return
    except Exception:
        pass
    await db.execute(
        """INSERT INTO messages (id, conversation_id, role, content, model_id, memory_eligible)
           VALUES (?, ?, 'assistant', ?, ?, ?) ON CONFLICT(id) DO NOTHING""",
        (assistant_msg_id, conversation_id, full_response, judge_model_id, eligible),
    )


async def executar_fusion(
    prompt: str,
    history: list,
    websocket: WebSocket,
    conversation_id: str,
    user_id: str | None = None,
    force_grounding: bool = False,
    web_search_blocked: bool = False,
    web_search_already_done: bool = False,
    client_timezone_offset: int | None = None,
    user_msg_id: str | None = None,
    web_search_used: bool = False,
    web_search_query: str | None = None,
    web_search_sources: list[dict] | None = None,
    process_steps: list[dict] | None = None,
    turn_id: str | None = None,
    fallback_requirements: FallbackRequirements | None = None,
    assistant_message_id: str | None = None,
    turn_accepted_at: float | None = None,
    request_id: str | None = None,
    fusion_snapshot: FusionRuntimeSnapshot | None = None,
    active_turn: Any | None = None,
    active_project_id: str | None = None,
    use_memory: bool = False,
    bypass_cache: bool = False,
    attachment_ids: list[str] | None = None,
    memory_used: list[dict] | None = None,
    project_sources: list[dict] | None = None,
    memory_none_relevant: bool = False,
) -> FusionTurnResult:
    from backend.orchestration.ws_protocol import (
        StreamStartEvent,
        StreamTokenEvent,
        build_stream_end_failure,
        build_stream_end_success,
        dump_ws_event,
    )
    ws_lock = asyncio.Lock()
    fusion_entered_at = time.perf_counter()
    accepted_at = turn_accepted_at if turn_accepted_at is not None else fusion_entered_at
    metrics = FusionTurnMetrics(
        turn_opaque_id=turn_id or request_id or f"fusion-{uuid.uuid4().hex[:12]}",
        request_opaque_id=request_id,
        conversation_opaque_id=conversation_id or "",
        accepted_mono=accepted_at,
        fusion_entered_mono=fusion_entered_at,
    )
    metrics_token = set_current_fusion_metrics(metrics)

    # Etapa 03: snapshot de proveniência do contexto final autorizado. Com a
    # memória pessoal desligada nada de memória pessoal é exibido (defesa em
    # profundidade — o chamador já não injeta); fontes do projeto autorizado
    # seguem exibíveis.
    provenance_memory_used = (
        [dict(item) for item in (memory_used or []) if isinstance(item, dict)]
        if use_memory
        else []
    )
    provenance_project_sources = [
        dict(item) for item in (project_sources or []) if isinstance(item, dict)
    ]
    provenance_memory_used_json = (
        json.dumps(provenance_memory_used, ensure_ascii=False)
        if provenance_memory_used
        else None
    )
    provenance_project_sources_json = (
        json.dumps(provenance_project_sources, ensure_ascii=False)
        if provenance_project_sources
        else None
    )
    provenance_memory_none_relevant = bool(memory_none_relevant) if use_memory else False

    async def safe_send_json(payload: dict) -> bool:
        try:
            async with ws_lock:
                await websocket.send_json(payload)
            if hasattr(websocket, "has_subscribers"):
                return bool(websocket.has_subscribers)
            return True
        except Exception as e:
            logger.debug("fusion safe_send_json failed: %s", e)
            return False

    async def _send_terminal(payload: dict, *, outcome: str, reason: str) -> bool:
        delivered = await safe_send_json(payload)
        metrics.mark_terminal(outcome=outcome, reason=reason, delivered=delivered)
        return delivered

    async def _persist_failure_state(
        *,
        status: str,
        error_message: str,
        judge_mid: str | None = None,
        judge_pid: str | None = None,
        asst_msg_id: str | None = None,
        partial_text: str | None = None,
    ) -> None:
        if not request_id or not user_id:
            return
        try:
            from backend.database import upsert_chat_turn_state
            fdb = await get_db()
            try:
                await upsert_chat_turn_state(
                    fdb,
                    user_id=user_id,
                    request_id=request_id,
                    conversation_id=conversation_id,
                    project_id=active_project_id,
                    user_message_id=user_msg_id,
                    assistant_message_id=asst_msg_id,
                    status=status,
                    partial_content=partial_text,
                    model_id=judge_mid,
                    provider_id=judge_pid,
                    error_message=error_message,
                    memory_enabled=1 if use_memory else 0,
                )
            finally:
                await fdb.close()
        except Exception:
            logger.debug("fusion _persist_failure_state skipped", exc_info=True)

    async def _enqueue_completed_turn_jobs(
        db,
        *,
        completed_assistant_msg_id: str,
        model_id: str | None,
        provider_id: str | None,
    ) -> None:
        """Enfileira índice de projeto/extração do turno concluído (etapa 03).

        Mesma regra do chat comum para todos os desfechos de sucesso do
        Fusion (principal, cache exato e atalho trivial): com memória
        pessoal desligada nada é enfileirado; projeto autorizado já salvo
        continua sendo lido normalmente.
        """
        if not request_id or not user_id:
            return
        from backend.orchestration.background_jobs import enqueue_background_job

        if active_project_id and use_memory:
            await enqueue_background_job(
                db,
                job_type="project_turn_index",
                user_id=user_id,
                conversation_id=conversation_id,
                project_id=active_project_id,
                user_message_id=user_msg_id,
                assistant_message_id=completed_assistant_msg_id,
                request_id=request_id,
                commit=False,
            )
        if use_memory:
            from backend.memory import _read_profile_memory_state

            mem_on, mem_epoch = await _read_profile_memory_state(db, user_id)
            if mem_on:
                await enqueue_background_job(
                    db,
                    job_type="memory_extract",
                    user_id=user_id,
                    conversation_id=conversation_id,
                    project_id=active_project_id,
                    user_message_id=user_msg_id,
                    assistant_message_id=completed_assistant_msg_id,
                    request_id=request_id,
                    model_id=model_id,
                    provider_id=provider_id,
                    memory_epoch=mem_epoch,
                    commit=False,
                )

    try:
        db = await get_db()
        try:
            snapshot = fusion_snapshot or await load_fusion_runtime_snapshot(db)
            from backend.web_search import get_web_search_config
            search_config = await get_web_search_config(db)
        finally:
            await db.close()

        if not snapshot.is_valid:
            err_reason = snapshot.error_reason or "fusion_unconfigured"
            err_msg = snapshot.error_message or "Configuração do Fusion inválida."
            await _persist_failure_state(status="failed", error_message=err_msg)
            await safe_send_json({"type": "error", "message": err_msg, **({"turn_id": turn_id} if turn_id else {})})
            await _send_terminal(
                build_stream_end_failure(
                    reason=err_reason,
                    outcome="error",
                    conversation_id=conversation_id,
                    turn_id=turn_id,
                    finish_reason="error",
                    message=err_msg,
                ),
                outcome="error",
                reason=err_reason,
            )
            return FusionTurnResult(
                outcome="error",
                reason=err_reason,
                error_message=err_msg,
            )

        judge_provider_id = snapshot.judge_provider_id
        judge_model_id = snapshot.judge_model_id
        judge_system_prompt = snapshot.judge_system_prompt or JUDGE_SYSTEM_PROMPT_DEFAULT
        config_grounding = snapshot.grounding_enabled
        metrics.judge_model_id = judge_model_id
        metrics.judge_provider_id = judge_provider_id

        # Grounding roda se estiver habilitado na config do Fusion OU se o usuário
        # ativou a busca web nesta mensagem — sempre condicionado à busca web global.
        # Se a busca web global já foi executada para o prompt inicial, pulamos
        # a verificação factual para não repetir o trabalho e economizar tempo e quota.
        web_search_ok = bool(search_config and search_config.get("enabled"))
        # web_search_blocked (cliente enviou web_search_mode="off") vence
        # config do Fusion e force_grounding: nenhuma verificação factual roda.
        grounding_enabled = (
            (config_grounding or force_grounding)
            and web_search_ok
            and not web_search_blocked
            and not web_search_already_done
        )
        metrics.grounding_enabled = grounding_enabled

        modelos = [dict(m) for m in snapshot.models]
        metrics.planned_positions = len(modelos)

        # ── Verificar elegibilidade inicial e instanciar o Juiz ─────────────
        conn = await get_db()
        try:
            j_ok, j_reason, j_retry = await _check_judge_eligibility(
                conn, judge_model_id, judge_provider_id, user_id
            )
            if not j_ok:
                retry_hint = f" Tente novamente em {j_retry}s." if j_retry else ""
                err_msg = f"Modelo Juiz indisponível ({j_reason}).{retry_hint}"
                await _persist_failure_state(
                    status="failed",
                    error_message=err_msg,
                    judge_mid=judge_model_id,
                    judge_pid=judge_provider_id,
                )
                await safe_send_json({"type": "error", "message": err_msg, **({"turn_id": turn_id} if turn_id else {})})
                await _send_terminal(
                    build_stream_end_failure(
                        reason=f"judge_unavailable:{j_reason}",
                        outcome="error",
                        conversation_id=conversation_id,
                        turn_id=turn_id,
                        finish_reason="error",
                        message=err_msg,
                    ),
                    outcome="error",
                    reason=f"judge_unavailable:{j_reason}",
                )
                return FusionTurnResult(
                    outcome="error",
                    reason=f"judge_unavailable:{j_reason}",
                    judge_model_id=judge_model_id,
                    judge_provider_id=judge_provider_id,
                    error_message=err_msg,
                )
            provider_juiz = await get_provider(judge_provider_id, conn, user_id=user_id)
            judge_model_name = await get_model_name(judge_model_id, conn)
        finally:
            await conn.close()

        # ── F-08: Cache exato isolado do Fusion (desligado por padrão) ───────
        cache_eligible = _is_fusion_cache_eligible(
            user_id=user_id,
            bypass_cache=bypass_cache,
            grounding_enabled=grounding_enabled,
            force_grounding=force_grounding,
            web_search_used=web_search_used,
            web_search_already_done=web_search_already_done,
            attachment_ids=attachment_ids,
            history=history,
            prompt=prompt,
        )
        cache_payload: dict[str, Any] | None = None
        if FUSION_EXACT_CACHE_ENABLED and cache_eligible:
            from backend.cache.manager import cache_manager
            cache_payload = _build_fusion_cache_payload(
                prompt=prompt,
                history=history,
                snapshot=snapshot,
                active_project_id=active_project_id,
                use_memory=bool(use_memory),
                fallback_requirements=fallback_requirements,
            )
            hit = await cache_manager.get_exact_fusion(
                judge_model_id, cache_payload, user_id=user_id
            )
            if hit and hit.response:
                try:
                    cached_obj = json.loads(hit.response)
                    cached_text = str(cached_obj.get("public_text") or "")
                except Exception:
                    cached_text = ""
                if cached_text:
                    metrics.cache_hit = True
                    assistant_msg_id = assistant_message_id or str(uuid.uuid4())
                    await safe_send_json(dump_ws_event(StreamStartEvent(
                        conversation_id=conversation_id,
                        turn_id=turn_id,
                        from_cache=True,
                        model_id=judge_model_id,
                        provider_id=judge_provider_id,
                    )))
                    await safe_send_json(dump_ws_event(StreamTokenEvent(content=cached_text)))
                    cdb = await get_db()
                    try:
                        await _persist_fusion_assistant_message(
                            cdb,
                            assistant_msg_id=assistant_msg_id,
                            conversation_id=conversation_id,
                            full_response=cached_text,
                            judge_model_id=judge_model_id,
                            judge_provider_id=judge_provider_id,
                            fusion_metadata_json=None,
                            turn_status="completed",
                            use_memory=bool(use_memory),
                            memory_used_json=provenance_memory_used_json,
                            project_sources_json=provenance_project_sources_json,
                        )
                        await cdb.execute(
                            "UPDATE conversations SET updated_at = datetime('now') WHERE id = ?",
                            (conversation_id,),
                        )
                        if request_id and user_id:
                            from backend.database import upsert_chat_turn_state
                            await upsert_chat_turn_state(
                                cdb,
                                user_id=user_id,
                                request_id=request_id,
                                conversation_id=conversation_id,
                                project_id=active_project_id,
                                user_message_id=user_msg_id,
                                assistant_message_id=assistant_msg_id,
                                status="completed",
                                partial_content=cached_text,
                                model_id=judge_model_id,
                                provider_id=judge_provider_id,
                                commit=False,
                                memory_enabled=1 if use_memory else 0,
                            )
                        await _enqueue_completed_turn_jobs(
                            cdb,
                            completed_assistant_msg_id=assistant_msg_id,
                            model_id=judge_model_id,
                            provider_id=judge_provider_id,
                        )
                        await cdb.commit()
                        if active_turn is not None:
                            active_turn.completed_committed = True
                        if request_id and user_id:
                            try:
                                from backend.orchestration.background_jobs import wake_worker
                                wake_worker()
                            except Exception:
                                pass
                    finally:
                        await cdb.close()
                    metrics.mark_server_completed()
                    await _send_terminal(
                        build_stream_end_success(
                            message_id=assistant_msg_id,
                            conversation_id=conversation_id,
                            turn_id=turn_id,
                            from_cache=True,
                            memory_used=provenance_memory_used or None,
                            memory_none_relevant=provenance_memory_none_relevant,
                            project_sources=provenance_project_sources or None,
                            final_model_id=judge_model_id,
                            final_provider_id=judge_provider_id,
                        ),
                        outcome="success",
                        reason="cache_hit",
                    )
                    return FusionTurnResult(
                        outcome="success",
                        reason="cache_hit",
                        message_id=assistant_msg_id,
                        public_text=cached_text,
                        judge_model_id=judge_model_id,
                        judge_provider_id=judge_provider_id,
                    )

        # ── F-09: Atalho experimental para saudações puras (desligado por padrão) ──
        is_trivial_greeting_turn = is_fusion_trivial_greeting(
            prompt,
            history,
            active_project_id=active_project_id,
            memory_used=bool(use_memory),
            attachment_ids=attachment_ids,
            web_search=bool(force_grounding or web_search_used or grounding_enabled),
        )
        if is_trivial_greeting_turn:
            if not FUSION_TRIVIAL_SHORTCUT_ENABLED:
                metrics.shortcut_used = "shadow:trivial_greeting"
            else:
                metrics.shortcut_used = "trivial_greeting_judge_only"
                sc_gate_ok, sc_gate_reason = await _acquire_generation_gate(
                    judge_provider_id, judge_model_id, reserve_for_judge_provider=None
                )
                if not sc_gate_ok:
                    err_msg = f"Modelo Juiz indisponível ({sc_gate_reason})."
                    await _persist_failure_state(
                        status="failed", error_message=err_msg,
                        judge_mid=judge_model_id, judge_pid=judge_provider_id,
                    )
                    await safe_send_json({"type": "error", "message": err_msg, **({"turn_id": turn_id} if turn_id else {})})
                    await _send_terminal(
                        build_stream_end_failure(
                            reason=f"judge_unavailable:{sc_gate_reason}",
                            outcome="error",
                            conversation_id=conversation_id,
                            turn_id=turn_id,
                            finish_reason="error",
                            message=err_msg,
                        ),
                        outcome="error",
                        reason=f"judge_unavailable:{sc_gate_reason}",
                    )
                    return FusionTurnResult(
                        outcome="error",
                        reason=f"judge_unavailable:{sc_gate_reason}",
                        judge_model_id=judge_model_id,
                        judge_provider_id=judge_provider_id,
                        error_message=err_msg,
                    )

                metrics.start_phase("judge")
                sc_metric = metrics.start_attempt(
                    role="judge",
                    logical_attempt=1,
                    original_model_id=judge_model_id,
                    effective_model_id=judge_model_name or judge_model_id,
                    provider_id=judge_provider_id,
                )
                sc_text = ""
                sc_yielded = False
                try:
                    await safe_send_json(dump_ws_event(StreamStartEvent(
                        conversation_id=conversation_id,
                        turn_id=turn_id,
                        from_cache=False,
                        model_id=judge_model_id,
                        provider_id=judge_provider_id,
                    )))

                    async def _stream_shortcut() -> str:
                        nonlocal sc_yielded
                        acc = ""
                        async for tok in provider_juiz.stream_chat(model=judge_model_name, messages=history):
                            s = str(tok)
                            if s:
                                if not sc_yielded:
                                    metrics.mark_attempt_first_chunk(sc_metric)
                                    sc_yielded = True
                                acc += s
                                await safe_send_json(dump_ws_event(StreamTokenEvent(content=s)))
                        return acc

                    sc_text = await asyncio.wait_for(_stream_shortcut(), timeout=TIMEOUT_JUIZ)
                    await _record_fusion_success(judge_model_id, judge_provider_id)
                    metrics.finish_attempt(sc_metric, outcome="success" if sc_text.strip() else "empty", provider=provider_juiz)
                except asyncio.CancelledError:
                    metrics.finish_attempt(sc_metric, outcome="cancelled", reason="cancelled", provider=provider_juiz)
                    raise
                except Exception as exc:
                    classification, http_status = await _record_fusion_failure(
                        judge_model_id, judge_provider_id, exc,
                        api_key=getattr(provider_juiz, "api_key", None), has_yielded=sc_yielded,
                    )
                    err_reason = classification.get("reason") or "judge_error"
                    metrics.finish_attempt(sc_metric, outcome="error", reason=err_reason, http_status=http_status, provider=provider_juiz)
                    raise
                finally:
                    _release_generation_gate(judge_provider_id, judge_model_id, sc_gate_ok)
                    metrics.end_phase("judge")

                assistant_msg_id = assistant_message_id or str(uuid.uuid4())
                sdb = await get_db()
                try:
                    await _persist_fusion_assistant_message(
                        sdb,
                        assistant_msg_id=assistant_msg_id,
                        conversation_id=conversation_id,
                        full_response=sc_text,
                        judge_model_id=judge_model_id,
                        judge_provider_id=judge_provider_id,
                        fusion_metadata_json=None,
                        turn_status="completed",
                        use_memory=bool(use_memory),
                        memory_used_json=provenance_memory_used_json,
                        project_sources_json=provenance_project_sources_json,
                    )
                    await sdb.execute(
                        "UPDATE conversations SET updated_at = datetime('now') WHERE id = ?",
                        (conversation_id,),
                    )
                    if request_id and user_id:
                        from backend.database import upsert_chat_turn_state
                        await upsert_chat_turn_state(
                            sdb,
                            user_id=user_id,
                            request_id=request_id,
                            conversation_id=conversation_id,
                            project_id=active_project_id,
                            user_message_id=user_msg_id,
                            assistant_message_id=assistant_msg_id,
                            status="completed",
                            partial_content=sc_text,
                            model_id=judge_model_id,
                            provider_id=judge_provider_id,
                            commit=False,
                            memory_enabled=1 if use_memory else 0,
                        )
                    await _enqueue_completed_turn_jobs(
                        sdb,
                        completed_assistant_msg_id=assistant_msg_id,
                        model_id=judge_model_id,
                        provider_id=judge_provider_id,
                    )
                    await sdb.commit()
                    if active_turn is not None:
                        active_turn.completed_committed = True
                    if request_id and user_id:
                        try:
                            from backend.orchestration.background_jobs import wake_worker
                            wake_worker()
                        except Exception:
                            pass
                finally:
                    await sdb.close()
                metrics.mark_server_completed()
                await _send_terminal(
                    build_stream_end_success(
                        message_id=assistant_msg_id,
                        conversation_id=conversation_id,
                        turn_id=turn_id,
                        from_cache=False,
                        memory_used=provenance_memory_used or None,
                        memory_none_relevant=provenance_memory_none_relevant,
                        project_sources=provenance_project_sources or None,
                        final_model_id=judge_model_id,
                        final_provider_id=judge_provider_id,
                    ),
                    outcome="success",
                    reason="trivial_greeting_shortcut",
                )
                return FusionTurnResult(
                    outcome="success",
                    reason="trivial_greeting_shortcut",
                    message_id=assistant_msg_id,
                    public_text=sc_text,
                    judge_model_id=judge_model_id,
                    judge_provider_id=judge_provider_id,
                    positions=[],
                )

        # ── Refinamento da Pergunta (condicional) ────────────────────────────
        # Só refina se houver sinais de ambiguidade (pronomes, referências a
        # contexto anterior). Perguntas auto-contidas pulam direto pro fan-out,
        # evitando 5-45s de latência desnecessária no free-tier.
        prompt_refinado = prompt
        if _precisa_refinar(prompt, history):
            metrics.start_phase("refining")
            await safe_send_json({"type": "fusion_phase", "phase": "refining"})
            try:
                prompt_refinado = await _refinar_pergunta(provider_juiz, judge_model_name, prompt, history)
            finally:
                metrics.end_phase("refining")

        # ── Agora sim mostra os modelos — sem espera fantasma ────────────────
        metrics.panel_started = True
        metrics.start_phase("proposers")
        await safe_send_json({
            "type": "fusion_start",
            "models": [m["model_id"] for m in modelos],
        })
        await safe_send_json({"type": "fusion_phase", "phase": "proposers"})

        # Prepara cópia isolada do histórico para os proposers sem mutar `history` original
        proposer_base_messages = prepare_proposer_messages(
            history,
            original_prompt=prompt,
            refined_prompt=prompt_refinado,
            critique_suffix=SELF_CRITIQUE_SUFFIX,
        )

        if prompt_refinado != prompt:
            await safe_send_json({
                "type": "fusion_refined_prompt",
                "prompt": prompt_refinado
            })

        provider_lock = asyncio.Lock()
        reserved_providers: dict[str, int] = {
            m["provider_id"]: m.get("position", idx)
            for idx, m in enumerate(modelos)
            if m.get("provider_id")
        }

        async def chamar_modelo(modelo: dict) -> dict:
            from backend.ranking.failover import resolve_model_with_failover
            original_model_id = modelo["model_id"]
            slot_position = modelo.get("position", 0)
            slot_started_mono = time.perf_counter()
            slot_deadline = time.monotonic() + TIMEOUT_MODELO_PARALELO
            attempted_models: list[str] = []
            last_failover_reason = "error"
            max_attempts = 2
            last_error_reason: str | None = None
            last_effective_model_id = original_model_id
            last_effective_provider_id = modelo.get("provider_id") or ""
            last_attempt_num = 1
            last_was_fallback = False
            last_original_model_id: str | None = None

            slot_dispatched = False
            for attempt in range(1, max_attempts + 1):
                remaining = slot_deadline - time.monotonic()
                if remaining <= 0.01:
                    last_error_reason = last_error_reason or "timeout"
                    break

                final_model_id = original_model_id
                final_provider_id = modelo.get("provider_id") or ""
                provider = None
                model_name = original_model_id
                history_com_critica: list[dict[str, Any]] = []
                has_yielded = False
                is_fallback = attempt > 1
                attempt_metric = None
                gate_acquired = False
                last_attempt_num = attempt

                try:
                    async def _resolve_slot_db() -> bool:
                        nonlocal final_model_id, final_provider_id, last_effective_model_id
                        nonlocal last_effective_provider_id, is_fallback, last_was_fallback
                        nonlocal last_original_model_id, provider, model_name, history_com_critica
                        conn = await get_db()
                        try:
                            async with provider_lock:
                                excluded_providers = {
                                    pid for pid, pos in reserved_providers.items() if pos != slot_position
                                }
                                try:
                                    resolved = await resolve_model_with_failover(
                                        original_model_id,
                                        conn,
                                        failover_reason=last_failover_reason,
                                        force_skip=(attempt > 1),
                                        exclude_model_ids=attempted_models or None,
                                        user_id=user_id,
                                        requirements=fallback_requirements,
                                        exclude_provider_ids=excluded_providers or None,
                                    )
                                except TypeError:
                                    resolved = await resolve_model_with_failover(
                                        original_model_id,
                                        conn,
                                        failover_reason=last_failover_reason,
                                        force_skip=(attempt > 1),
                                        exclude_model_ids=attempted_models or None,
                                        user_id=user_id,
                                        requirements=fallback_requirements,
                                    )
                                if resolved.model_id in attempted_models:
                                    return False
                                if (
                                    resolved.provider_id in reserved_providers
                                    and reserved_providers[resolved.provider_id] != slot_position
                                ):
                                    raise NoAvailableModelError(
                                        f"Provedor '{resolved.provider_id}' reservado por outra posição."
                                    )
                                # Atualiza reserva atômica desta posição
                                for prev_pid, prev_pos in list(reserved_providers.items()):
                                    if prev_pos == slot_position and prev_pid != resolved.provider_id:
                                        reserved_providers.pop(prev_pid, None)
                                if resolved.provider_id:
                                    reserved_providers[resolved.provider_id] = slot_position

                            final_model_id = resolved.model_id
                            final_provider_id = resolved.provider_id
                            last_effective_model_id = final_model_id
                            last_effective_provider_id = final_provider_id
                            attempted_models.append(final_model_id)

                            is_fallback = bool(resolved.was_failover or attempt > 1)
                            last_was_fallback = is_fallback
                            last_original_model_id = resolved.original_model_id if is_fallback else None

                            provider = await get_provider(final_provider_id, conn, user_id=user_id)
                            model_name = await get_model_name(final_model_id, conn)
                            history_com_critica, _ = await fit_proposer_messages_for_model(
                                conn,
                                proposer_base_messages,
                                model_id=final_model_id,
                                provider_id=final_provider_id,
                            )
                            return True
                        finally:
                            await conn.close()

                    slot_ready = await asyncio.wait_for(
                        _resolve_slot_db(),
                        timeout=max(0.01, slot_deadline - time.monotonic()),
                    )
                    if not slot_ready:
                        break

                    # Entrega WS fora do prazo da posição
                    await safe_send_json({
                        "type": "fusion_status",
                        "model_id": original_model_id,
                        "position": slot_position,
                        "resolved_model_id": final_model_id,
                        "provider_id": final_provider_id,
                        "attempt": attempt,
                        "status": "running",
                        "was_fallback": is_fallback,
                        "original_model_id": last_original_model_id,
                    })

                    gate_remaining = slot_deadline - time.monotonic()
                    if gate_remaining <= 0.01:
                        raise asyncio.TimeoutError()

                    gate_acquired, gate_reason = await asyncio.wait_for(
                        _acquire_generation_gate(
                            final_provider_id,
                            final_model_id,
                            reserve_for_judge_provider=judge_provider_id,
                        ),
                        timeout=max(0.01, gate_remaining),
                    )
                    if not gate_acquired:
                        last_error_reason = gate_reason or "rate_limit_preventive"
                        rej_gate = metrics.start_attempt(
                            role="proposer",
                            position=modelo.get("position"),
                            logical_attempt=attempt,
                            original_model_id=original_model_id,
                            effective_model_id=final_model_id,
                            provider_id=final_provider_id,
                            was_failover=is_fallback,
                            dispatched_to_provider=False,
                        )
                        metrics.finish_attempt(rej_gate, outcome="rejected_local", reason=last_error_reason)
                        if (
                            attempt < max_attempts
                            and (slot_deadline - time.monotonic()) > 5.0
                        ):
                            last_failover_reason = last_error_reason
                            continue
                        break

                    if not slot_dispatched:
                        slot_dispatched = True
                        metrics.dispatched_positions += 1
                    attempt_metric = metrics.start_attempt(
                        role="proposer",
                        position=modelo.get("position"),
                        logical_attempt=attempt,
                        original_model_id=original_model_id,
                        effective_model_id=final_model_id,
                        provider_id=final_provider_id,
                        was_failover=is_fallback,
                        dispatched_to_provider=True,
                    )

                    async def _stream():
                        nonlocal has_yielded
                        texto = ""
                        async for token in provider.stream_chat(model=model_name, messages=history_com_critica):
                            if not has_yielded and str(token):
                                metrics.mark_attempt_first_chunk(attempt_metric)
                            has_yielded = True
                            texto += str(token)
                        return texto

                    stream_remaining = slot_deadline - time.monotonic()
                    if stream_remaining <= 0.01:
                        raise asyncio.TimeoutError()
                    resposta = await asyncio.wait_for(_stream(), timeout=max(0.01, stream_remaining))
                    await _record_fusion_success(final_model_id, final_provider_id)

                    # Extrai a auto-crítica [CONFIANCA: ...] e valida que há conteúdo útil
                    resposta_limpa, confianca, motivo_confianca = _extrair_confianca(resposta)
                    useful_text = _extract_useful_text(resposta_limpa)
                    if not useful_text:
                        had_reasoning = bool(_REASONING_BLOCK_RE.search(resposta or "") or _OPEN_REASONING_RE.search(resposta or ""))
                        empty_reason = "reasoning_only" if had_reasoning else "empty_response"
                        last_error_reason = empty_reason
                        metrics.finish_attempt(
                            attempt_metric,
                            outcome="empty",
                            reason=empty_reason,
                            provider=provider,
                        )
                        if attempt < max_attempts and (slot_deadline - time.monotonic()) > 5.0:
                            last_failover_reason = empty_reason
                            continue
                        break

                    metrics.finish_attempt(
                        attempt_metric,
                        outcome="success",
                        provider=provider,
                    )
                    slot_duration_ms = round((time.perf_counter() - slot_started_mono) * 1000.0, 2)

                    await safe_send_json({
                        "type": "fusion_status",
                        "model_id": original_model_id,
                        "position": slot_position,
                        "resolved_model_id": final_model_id,
                        "provider_id": final_provider_id,
                        "attempt": attempt,
                        "status": "done",
                        "response": resposta_limpa,
                        "confidence": confianca,
                        "confidence_reason": motivo_confianca,
                        "was_fallback": is_fallback,
                        "original_model_id": last_original_model_id,
                        "duration_ms": slot_duration_ms,
                        "error_reason": None,
                    })
                    return {
                        "model_id": original_model_id,
                        "position": slot_position,
                        "resolved_model_id": final_model_id,
                        "provider_id": final_provider_id,
                        "attempt": attempt,
                        "response": resposta_limpa,
                        "confidence": confianca,
                        "confidence_reason": motivo_confianca,
                        "status": "done",
                        "was_fallback": is_fallback,
                        "original_model_id": last_original_model_id,
                        "duration_ms": slot_duration_ms,
                        "error_reason": None,
                    }

                except asyncio.CancelledError:
                    if attempt_metric is not None:
                        metrics.finish_attempt(
                            attempt_metric,
                            outcome="cancelled",
                            reason="cancelled",
                            provider=provider,
                        )
                    raise

                except asyncio.TimeoutError:
                    logger.warning(
                        "fusion: timeout no modelo %s (efetivo=%s, provedor=%s)",
                        original_model_id, final_model_id, final_provider_id or "-",
                    )
                    if attempt_metric is not None:
                        metrics.finish_attempt(
                            attempt_metric,
                            outcome="timeout",
                            reason="timeout",
                            provider=provider,
                        )
                    try:
                        from backend.ranking.health_registry import health_registry
                        health_registry.record_failure(
                            final_model_id, final_provider_id, "TIMEOUT",
                            stage="mid_stream" if has_yielded else "pre_stream",
                        )
                    except Exception:
                        pass
                    last_error_reason = "timeout"
                    break

                except FusionBudgetExceededError as budget_exc:
                    last_error_reason = "input_budget_exceeded"
                    if not slot_dispatched:
                        metrics.rejected_positions += 1
                    rej_budget = metrics.start_attempt(
                        role="proposer",
                        position=modelo.get("position"),
                        logical_attempt=attempt,
                        original_model_id=original_model_id,
                        effective_model_id=final_model_id,
                        provider_id=final_provider_id,
                        was_failover=is_fallback,
                        dispatched_to_provider=False,
                    )
                    metrics.finish_attempt(rej_budget, outcome="rejected_local", reason=last_error_reason)
                    logger.warning(
                        "fusion: orçamento de entrada excedido para %s (%s): %s",
                        original_model_id, final_model_id, budget_exc,
                    )
                    if attempt < max_attempts and (slot_deadline - time.monotonic()) > 5.0:
                        last_failover_reason = last_error_reason
                        continue
                    break

                except NoAvailableModelError:
                    if attempt == 1:
                        logger.warning("fusion: nenhum modelo disponível para %s", original_model_id)
                    else:
                        logger.info("fusion: sem candidato reserva para %s após falha do primário", original_model_id)
                    last_error_reason = last_error_reason or "no_available_model"
                    if not slot_dispatched:
                        metrics.rejected_positions += 1
                    rej_metric = metrics.start_attempt(
                        role="proposer",
                        position=modelo.get("position"),
                        logical_attempt=attempt,
                        original_model_id=original_model_id,
                        effective_model_id=final_model_id,
                        provider_id=final_provider_id,
                        was_failover=is_fallback,
                        dispatched_to_provider=False,
                    )
                    metrics.finish_attempt(rej_metric, outcome="rejected_local", reason=last_error_reason)
                    break

                except Exception as e:
                    classification, http_status = await _record_fusion_failure(
                        final_model_id,
                        final_provider_id,
                        e,
                        api_key=getattr(provider, "api_key", None),
                        has_yielded=has_yielded,
                    )
                    err_reason = classification.get("reason") or classification.get("outcome") or "provider_error"
                    if attempt_metric is not None:
                        metrics.finish_attempt(
                            attempt_metric,
                            outcome="error",
                            reason=err_reason,
                            http_status=http_status,
                            provider=provider,
                        )
                    else:
                        local_err_metric = metrics.start_attempt(
                            role="proposer",
                            position=modelo.get("position"),
                            logical_attempt=attempt,
                            original_model_id=original_model_id,
                            effective_model_id=final_model_id,
                            provider_id=final_provider_id,
                            was_failover=is_fallback,
                            dispatched_to_provider=False,
                        )
                        metrics.finish_attempt(
                            local_err_metric,
                            outcome="error",
                            reason=err_reason,
                            http_status=http_status,
                            provider=provider,
                        )
                    logger.error(
                        "fusion: erro no modelo %s (efetivo=%s, provedor=%s, tipo=%s, status=%s, motivo=%s)",
                        original_model_id,
                        final_model_id,
                        final_provider_id or "-",
                        type(e).__name__,
                        http_status if http_status is not None else "-",
                        err_reason,
                    )
                    last_error_reason = err_reason
                    if (
                        attempt < max_attempts
                        and not has_yielded
                        and classification.get("outcome") not in ("INVALID_REQUEST", "CANCELLED")
                        and (slot_deadline - time.monotonic()) > 5.0
                    ):
                        last_failover_reason = err_reason
                        continue
                    break
                finally:
                    _release_generation_gate(final_provider_id, final_model_id, gate_acquired)

            slot_duration_ms = round((time.perf_counter() - slot_started_mono) * 1000.0, 2)
            err_payload = {
                "type": "fusion_status",
                "model_id": original_model_id,
                "position": slot_position,
                "resolved_model_id": last_effective_model_id,
                "provider_id": last_effective_provider_id,
                "attempt": last_attempt_num,
                "status": "error",
                "was_fallback": last_was_fallback,
                "original_model_id": last_original_model_id,
                "duration_ms": slot_duration_ms,
            }
            if last_error_reason:
                err_payload["error_reason"] = last_error_reason
            await safe_send_json(err_payload)
            return {
                "model_id": original_model_id,
                "position": slot_position,
                "resolved_model_id": last_effective_model_id,
                "provider_id": last_effective_provider_id,
                "attempt": last_attempt_num,
                "response": "",
                "confidence": None,
                "confidence_reason": None,
                "status": "error",
                "was_fallback": last_was_fallback,
                "original_model_id": last_original_model_id,
                "duration_ms": slot_duration_ms,
                "error_reason": last_error_reason,
            }

        async def _run_slot_safe(modelo: dict, idx: int) -> dict:
            try:
                return await chamar_modelo(modelo)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error("fusion: falha inesperada fora do loop de posição %s: %s", modelo.get("model_id"), exc, exc_info=True)
                pos = modelo.get("position", idx)
                err_payload = {
                    "type": "fusion_status",
                    "model_id": modelo["model_id"],
                    "position": pos,
                    "resolved_model_id": modelo["model_id"],
                    "provider_id": modelo.get("provider_id") or "",
                    "attempt": 1,
                    "status": "error",
                    "was_fallback": False,
                    "original_model_id": None,
                    "error_reason": "unexpected_slot_error",
                }
                await safe_send_json(err_payload)
                return {
                    **err_payload,
                    "response": "",
                    "confidence": None,
                    "confidence_reason": None,
                    "duration_ms": 0.0,
                }

        def _extract_value_tokens(text: str) -> set[str]:
            return set(re.findall(r"[0-9a-zA-ZÀ-ÿ]{3,}", (text or "").lower()))

        proposer_tasks = [asyncio.create_task(_run_slot_safe(m, idx)) for idx, m in enumerate(modelos)]
        proposer_results_by_pos: dict[int, dict] = {}
        valid_so_far: list[dict] = []
        try:
            for fut in asyncio.as_completed(proposer_tasks):
                res_item = await fut
                pos_key = int(res_item.get("position", len(proposer_results_by_pos)))
                proposer_results_by_pos[pos_key] = res_item
                if res_item.get("status") == "done" and res_item.get("response"):
                    valid_so_far.append(res_item)
                    if len(modelos) >= 3 and len(valid_so_far) == 2 and metrics.t2_quorum_ms is None:
                        metrics.t2_quorum_ms = metrics.rel_ms()
        finally:
            pending_tasks = [t for t in proposer_tasks if not t.done()]
            if pending_tasks:
                for t in pending_tasks:
                    t.cancel()
                await asyncio.gather(*pending_tasks, return_exceptions=True)
            reserved_providers.clear()
            metrics.end_phase("proposers")

        proposer_results = [
            proposer_results_by_pos[m.get("position", idx)]
            for idx, m in enumerate(modelos)
            if m.get("position", idx) in proposer_results_by_pos
        ]
        if len(modelos) >= 3:
            metrics.t3_panel_done_ms = metrics.rel_ms()
            if len(valid_so_far) >= 3:
                base_tokens = (
                    _extract_value_tokens(valid_so_far[0].get("response", ""))
                    | _extract_value_tokens(valid_so_far[1].get("response", ""))
                )
                third_tokens = _extract_value_tokens(valid_so_far[2].get("response", ""))
                metrics.third_added_value = bool(third_tokens - base_tokens)
            else:
                metrics.third_added_value = False
        respostas_validas = [r for r in proposer_results if r["status"] == "done" and r["response"]]
        metrics.valid_positions = len(respostas_validas)

        if not respostas_validas:
            message = "Nenhum modelo retornou resposta válida."
            await _persist_failure_state(
                status="failed",
                error_message=message,
                judge_mid=judge_model_id,
                judge_pid=judge_provider_id,
            )
            await safe_send_json({"type": "error", "message": message, **({"turn_id": turn_id} if turn_id else {})})
            await _send_terminal(
                build_stream_end_failure(
                    reason="fusion_no_proposals", outcome="empty", conversation_id=conversation_id,
                    turn_id=turn_id, message=message,
                ),
                outcome="empty",
                reason="fusion_no_proposals",
            )
            return FusionTurnResult(
                outcome="empty",
                reason="fusion_no_proposals",
                judge_model_id=judge_model_id,
                judge_provider_id=judge_provider_id,
                positions=proposer_results,
                error_message=message,
            )

        blinded_proposals = blind_and_permute_proposals(
            respostas_validas,
            seed_key=turn_id or request_id or conversation_id,
        )

        # ── Grounding: detectar claims verificáveis e buscar na web ────────
        grounding_texto = ""
        grounding_unavailable = False
        queries: list[str] = []
        if grounding_enabled:
            metrics.start_phase("grounding")
            await safe_send_json({"type": "fusion_grounding", "status": "checking"})
            try:
                queries = await asyncio.wait_for(
                    _detectar_claims_verificaveis(
                        provider_juiz, judge_model_name, prompt, blinded_proposals
                    ),
                    timeout=TIMEOUT_DETECCAO_CLAIMS,
                )
            except asyncio.TimeoutError:
                logger.warning("fusion grounding: timeout na detecção de claims — seguindo sem grounding")
                queries = []
                grounding_unavailable = True

            if getattr(metrics, "grounding_unavailable_reason", None):
                grounding_unavailable = True

            metrics.grounding_queries_count = len(queries)
            if queries:
                metrics.grounding_searches_count = len(queries)
                await safe_send_json({
                    "type": "fusion_grounding",
                    "status": "searching",
                    "queries": queries,
                })
                search_tasks = [asyncio.create_task(_buscar_web(q, search_config)) for q in queries]
                try:
                    raw_search_batches = await asyncio.gather(*search_tasks, return_exceptions=True)
                finally:
                    pending_search = [t for t in search_tasks if not t.done()]
                    if pending_search:
                        for t in pending_search:
                            t.cancel()
                        await asyncio.gather(*pending_search, return_exceptions=True)
                resultados_busca = [
                    batch for batch in raw_search_batches
                    if isinstance(batch, list)
                ]
                from backend.web_search.formatter import build_canonical_sources, format_search_results

                search_rows = deduplicate_search_rows([row for batch in resultados_busca for row in batch])
                fontes = build_canonical_sources(search_rows)
                if fontes:
                    web_search_used = True
                    web_search_query = queries[0]
                    web_search_sources = fontes
                    grounding_texto = format_search_results(
                        search_rows,
                        web_search_query,
                        template=search_config.get("injection_template"),
                        canonical_sources=fontes,
                    )

            metrics.grounding_found = bool(grounding_texto)
            metrics.grounding_duration_ms = metrics.end_phase("grounding")
            await safe_send_json({
                "type": "fusion_grounding",
                "status": "done",
                "found": bool(grounding_texto),
            })

        # ── Monta mensagens do Juiz: system separado do conteúdo, cego e orçado ───────────
        import datetime
        if client_timezone_offset is not None:
            try:
                tz = datetime.timezone(datetime.timedelta(minutes=-int(client_timezone_offset)))
                current_date = datetime.datetime.now(tz).strftime("%d/%m/%Y %H:%M")
            except Exception:
                current_date = datetime.datetime.now().strftime("%d/%m/%Y %H:%M")
        else:
            current_date = datetime.datetime.now().strftime("%d/%m/%Y %H:%M")

        # Recheca elegibilidade e constrói mensagens orçadas do Juiz antes da síntese
        conn_j = await get_db()
        try:
            j_ok, j_reason, j_retry = await _check_judge_eligibility(
                conn_j, judge_model_id, judge_provider_id, user_id
            )
            if j_ok:
                mensagens_juiz, _ = await build_budgeted_judge_messages(
                    conn_j,
                    history,
                    judge_model_id=judge_model_id,
                    judge_provider_id=judge_provider_id,
                    original_prompt=prompt,
                    blinded_proposals=blinded_proposals,
                    judge_system_prompt=judge_system_prompt,
                    current_date=current_date,
                    grounding_texto=grounding_texto,
                    grounding_unavailable=grounding_unavailable,
                )
        except FusionBudgetExceededError as budget_exc:
            err_msg = str(budget_exc)
            await _persist_failure_state(
                status="failed",
                error_message=err_msg,
                judge_mid=judge_model_id,
                judge_pid=judge_provider_id,
            )
            await safe_send_json({"type": "error", "message": err_msg, **({"turn_id": turn_id} if turn_id else {})})
            await _send_terminal(
                build_stream_end_failure(
                    reason="judge_input_budget_exceeded",
                    outcome="error",
                    conversation_id=conversation_id,
                    turn_id=turn_id,
                    finish_reason="error",
                    message=err_msg,
                ),
                outcome="error",
                reason="judge_input_budget_exceeded",
            )
            return FusionTurnResult(
                outcome="error",
                reason="judge_input_budget_exceeded",
                judge_model_id=judge_model_id,
                judge_provider_id=judge_provider_id,
                sources=web_search_sources or [],
                positions=proposer_results,
                error_message=err_msg,
            )
        finally:
            await conn_j.close()

        if not j_ok:
            retry_hint = f" Tente novamente em {j_retry}s." if j_retry else ""
            err_msg = f"Modelo Juiz indisponível para síntese ({j_reason}).{retry_hint}"
            await _persist_failure_state(
                status="failed",
                error_message=err_msg,
                judge_mid=judge_model_id,
                judge_pid=judge_provider_id,
            )
            await safe_send_json({"type": "error", "message": err_msg, **({"turn_id": turn_id} if turn_id else {})})
            await _send_terminal(
                build_stream_end_failure(
                    reason=f"judge_unavailable:{j_reason}",
                    outcome="error",
                    conversation_id=conversation_id,
                    turn_id=turn_id,
                    finish_reason="error",
                    message=err_msg,
                ),
                outcome="error",
                reason=f"judge_unavailable:{j_reason}",
            )
            return FusionTurnResult(
                outcome="error",
                reason=f"judge_unavailable:{j_reason}",
                judge_model_id=judge_model_id,
                judge_provider_id=judge_provider_id,
                sources=web_search_sources or [],
                positions=proposer_results,
                error_message=err_msg,
            )

        judge_gate_acquired, judge_gate_reason = await _acquire_generation_gate(
            judge_provider_id, judge_model_id, reserve_for_judge_provider=None
        )
        if not judge_gate_acquired:
            err_msg = f"Modelo Juiz sem cota preventiva ou concorrência disponível ({judge_gate_reason})."
            rej_j = metrics.start_attempt(
                role="judge",
                logical_attempt=1,
                original_model_id=judge_model_id,
                effective_model_id=judge_model_name or judge_model_id,
                provider_id=judge_provider_id,
                dispatched_to_provider=False,
            )
            metrics.finish_attempt(rej_j, outcome="rejected_local", reason=judge_gate_reason)
            await _persist_failure_state(
                status="failed",
                error_message=err_msg,
                judge_mid=judge_model_id,
                judge_pid=judge_provider_id,
            )
            await safe_send_json({"type": "error", "message": err_msg, **({"turn_id": turn_id} if turn_id else {})})
            await _send_terminal(
                build_stream_end_failure(
                    reason=f"judge_unavailable:{judge_gate_reason}",
                    outcome="error",
                    conversation_id=conversation_id,
                    turn_id=turn_id,
                    finish_reason="error",
                    message=err_msg,
                ),
                outcome="error",
                reason=f"judge_unavailable:{judge_gate_reason}",
            )
            return FusionTurnResult(
                outcome="error",
                reason=f"judge_unavailable:{judge_gate_reason}",
                judge_model_id=judge_model_id,
                judge_provider_id=judge_provider_id,
                sources=web_search_sources or [],
                positions=proposer_results,
                error_message=err_msg,
            )

        metrics.start_phase("judge")
        metrics.mark_judge_start(judge_model_id, judge_provider_id)
        await safe_send_json({
            "type": "fusion_judge_start",
            "model_id": judge_model_id,
        })

        full_response = ""
        judge_partial_timeout = False
        judge_attempt = metrics.start_attempt(
            role="judge",
            logical_attempt=1,
            original_model_id=judge_model_id,
            effective_model_id=judge_model_name or judge_model_id,
            provider_id=judge_provider_id,
        )
        try:
            await safe_send_json(dump_ws_event(StreamStartEvent(
                conversation_id=conversation_id, turn_id=turn_id, from_cache=False,
            )))

            async def _stream_juiz():
                nonlocal full_response
                async for token in provider_juiz.stream_chat(
                    model=judge_model_name,
                    messages=mensagens_juiz,
                ):
                    token_str = str(token)
                    if token_str:
                        metrics.mark_attempt_first_chunk(judge_attempt)
                        metrics.mark_judge_raw_chunk()
                    full_response += token_str
                    delivered = await safe_send_json(
                        dump_ws_event(
                            StreamTokenEvent(content=token_str, turn_id=turn_id, conversation_id=conversation_id)
                        )
                    )
                    if has_visible_public_text(full_response):
                        metrics.mark_judge_public_text(delivered=delivered)

            await asyncio.wait_for(_stream_juiz(), timeout=TIMEOUT_JUIZ)
            await _record_fusion_success(judge_model_id, judge_provider_id)
            metrics.finish_attempt(
                judge_attempt,
                outcome="success" if full_response.strip() else "empty",
                provider=provider_juiz,
            )

        except asyncio.CancelledError:
            metrics.finish_attempt(judge_attempt, outcome="cancelled", reason="cancelled", provider=provider_juiz)
            metrics.end_phase("judge")
            raise

        except asyncio.TimeoutError:
            logger.error(
                "Fusion: timeout do juiz (%ss) conversation=%s judge=%s",
                TIMEOUT_JUIZ, conversation_id, judge_model_id,
            )
            metrics.finish_attempt(judge_attempt, outcome="timeout", reason="judge_timeout", provider=provider_juiz)
            try:
                from backend.ranking.health_registry import health_registry
                health_registry.record_failure(
                    judge_model_id, judge_provider_id, "TIMEOUT",
                    stage="mid_stream" if full_response else "pre_stream",
                )
            except Exception:
                pass
            if judge_timeout_action(full_response) == "error":
                metrics.end_phase("judge")
                timeout_msg = f"O juiz do Fusion excedeu o tempo limite ({TIMEOUT_JUIZ}s). Tente novamente."
                await _persist_failure_state(
                    status="timeout",
                    error_message=timeout_msg,
                    judge_mid=judge_model_id,
                    judge_pid=judge_provider_id,
                )
                await safe_send_json({
                    "type": "error",
                    "message": timeout_msg,
                    **({"turn_id": turn_id} if turn_id else {}),
                })
                await _send_terminal(
                    build_stream_end_failure(
                        reason="judge_timeout",
                        outcome="timeout",
                        conversation_id=conversation_id,
                        turn_id=turn_id,
                        finish_reason="timeout",
                        message=timeout_msg,
                    ),
                    outcome="timeout",
                    reason="judge_timeout",
                )
                return FusionTurnResult(
                    outcome="timeout",
                    reason="judge_timeout",
                    judge_model_id=judge_model_id,
                    judge_provider_id=judge_provider_id,
                    sources=web_search_sources or [],
                    positions=proposer_results,
                    error_message=timeout_msg,
                )
            judge_partial_timeout = True
        except Exception as e:
            classification, http_status = await _record_fusion_failure(
                judge_model_id,
                judge_provider_id,
                e,
                api_key=getattr(provider_juiz, "api_key", None),
                has_yielded=bool(full_response),
            )
            err_reason = classification.get("reason") or classification.get("outcome") or "error"
            metrics.finish_attempt(
                judge_attempt,
                outcome="error",
                reason=err_reason,
                http_status=http_status,
                provider=provider_juiz,
            )
            metrics.end_phase("judge")
            logger.error(
                "Fusion: erro no modelo Juiz %s (provedor=%s, tipo=%s, status=%s, motivo=%s)",
                judge_model_id,
                judge_provider_id or "-",
                type(e).__name__,
                http_status if http_status is not None else "-",
                err_reason,
            )
            safe_msg = "Erro ao sintetizar a resposta no modelo Juiz. Tente novamente."
            await _persist_failure_state(
                status="failed",
                error_message=safe_msg,
                judge_mid=judge_model_id,
                judge_pid=judge_provider_id,
            )
            await safe_send_json({"type": "error", "message": safe_msg, **({"turn_id": turn_id} if turn_id else {})})
            await _send_terminal(
                build_stream_end_failure(
                    reason="judge_error",
                    outcome="error",
                    conversation_id=conversation_id,
                    turn_id=turn_id,
                    finish_reason="error",
                    message=safe_msg,
                ),
                outcome="error",
                reason="judge_error",
            )
            return FusionTurnResult(
                outcome="error",
                reason="judge_error",
                judge_model_id=judge_model_id,
                judge_provider_id=judge_provider_id,
                sources=web_search_sources or [],
                positions=proposer_results,
                error_message=safe_msg,
            )
        finally:
            _release_generation_gate(judge_provider_id, judge_model_id, judge_gate_acquired)
        metrics.end_phase("judge")

        # Guarda anti-vazamento: o Juiz é instruído a não citar [CONFIANCA: ...],
        # mas removemos qualquer ocorrência residual antes de persistir.
        if CONFIDENCE_RE.search(full_response):
            full_response = CONFIDENCE_RE.sub("", full_response).strip()

        useful_judge_text = _extract_useful_text(full_response, strip_confidence=True)
        if not judge_partial_timeout and not useful_judge_text:
            empty_msg = "O modelo Juiz encerrou sem gerar uma resposta válida."
            await _persist_failure_state(
                status="failed",
                error_message=empty_msg,
                judge_mid=judge_model_id,
                judge_pid=judge_provider_id,
            )
            await safe_send_json({"type": "error", "message": empty_msg, **({"turn_id": turn_id} if turn_id else {})})
            await _send_terminal(
                build_stream_end_failure(
                    reason="judge_empty",
                    outcome="empty",
                    conversation_id=conversation_id,
                    turn_id=turn_id,
                    finish_reason="empty",
                    message=empty_msg,
                ),
                outcome="empty",
                reason="judge_empty",
            )
            return FusionTurnResult(
                outcome="empty",
                reason="judge_empty",
                judge_model_id=judge_model_id,
                judge_provider_id=judge_provider_id,
                sources=web_search_sources or [],
                positions=proposer_results,
                error_message=empty_msg,
            )

        if active_turn is not None and active_turn.stop_requested:
            raise asyncio.CancelledError()

        assistant_msg_id = assistant_message_id or str(uuid.uuid4())
        msg_turn_status = "partial" if judge_partial_timeout else "completed"

        # Prepara o objeto fusion_metadata com todo o histórico de raciocínio
        fusion_metadata = {
            "statuses": [
                {
                    "model_id": r.get("model_id"),
                    "position": r.get("position"),
                    "resolved_model_id": r.get("resolved_model_id", r.get("model_id")),
                    "provider_id": r.get("provider_id", ""),
                    "attempt": r.get("attempt", 1),
                    "status": r.get("status", "done"),
                    "response": r.get("response", ""),
                    "confidence": r.get("confidence"),
                    "confidence_reason": r.get("confidence_reason"),
                    "was_fallback": r.get("was_fallback", False),
                    "original_model_id": r.get("original_model_id"),
                    "duration_ms": r.get("duration_ms"),
                    "error_reason": r.get("error_reason"),
                }
                for r in proposer_results
            ],
            "judge_model_id": judge_model_id,
            "judge_provider_id": judge_provider_id,
            "is_partial": judge_partial_timeout,
            "grounding": {
                "status": "done",
                "queries": queries,
                "found": bool(grounding_texto),
            } if grounding_enabled else None,
            "refined_prompt": str(prompt_refinado) if (prompt_refinado and prompt_refinado != prompt) else None,
        }
        fusion_metadata_json = json.dumps(fusion_metadata, default=str, ensure_ascii=False)

        db = await get_db()
        try:
            await _persist_fusion_assistant_message(
                db,
                assistant_msg_id=assistant_msg_id,
                conversation_id=conversation_id,
                full_response=full_response,
                judge_model_id=judge_model_id,
                judge_provider_id=judge_provider_id,
                fusion_metadata_json=fusion_metadata_json,
                turn_status=msg_turn_status,
                use_memory=bool(use_memory),
                memory_used_json=provenance_memory_used_json,
                project_sources_json=provenance_project_sources_json,
            )
            await db.execute(
                "UPDATE conversations SET updated_at = datetime('now') WHERE id = ?",
                (conversation_id,),
            )

            # Salva metadados de busca na web e passos de processamento
            from backend.orchestration.persist_turn import save_web_search_metadata, save_process_steps
            if user_msg_id and web_search_used:
                await save_web_search_metadata(
                    db, user_msg_id, web_search_used, web_search_query or "", web_search_sources or []
                )
            if process_steps:
                await save_process_steps(db, assistant_msg_id, process_steps)

            if request_id and user_id:
                from backend.database import upsert_chat_turn_state
                await upsert_chat_turn_state(
                    db,
                    user_id=user_id,
                    request_id=request_id,
                    conversation_id=conversation_id,
                    project_id=active_project_id,
                    user_message_id=user_msg_id,
                    assistant_message_id=assistant_msg_id,
                    status="timeout" if judge_partial_timeout else "completed",
                    partial_content=full_response,
                    model_id=judge_model_id,
                    provider_id=judge_provider_id,
                    error_message=(
                        f"Juiz interrompido no limite de {TIMEOUT_JUIZ}s. Resposta parcial salva."
                        if judge_partial_timeout
                        else None
                    ),
                    commit=False,
                    memory_enabled=1 if use_memory else 0,
                )
                if not judge_partial_timeout:
                    await _enqueue_completed_turn_jobs(
                        db,
                        completed_assistant_msg_id=assistant_msg_id,
                        model_id=judge_model_id,
                        provider_id=judge_provider_id,
                    )

            if active_turn is not None and active_turn.stop_requested:
                try:
                    await db.rollback()
                except Exception:
                    pass
                raise asyncio.CancelledError()

            await db.commit()
            if not judge_partial_timeout and active_turn is not None:
                active_turn.completed_committed = True
            if request_id and user_id and not judge_partial_timeout:
                try:
                    from backend.orchestration.background_jobs import wake_worker as wake_background_worker
                    wake_background_worker()
                except Exception:
                    pass
        finally:
            await db.close()
        metrics.mark_server_completed()

        # ── Detectar e salvar artifacts (SOMENTE síntese completa, 1x por msg) ───
        artifacts_list = []

        if full_response and not judge_partial_timeout:
            try:
                from backend.orchestration.artifacts import detect_artifacts, save_artifact
                db = await get_db()
                try:
                    already_has_artifacts = False
                    try:
                        async with db.execute(
                            "SELECT 1 FROM artifacts WHERE msg_id = ? LIMIT 1",
                            (assistant_msg_id,),
                        ) as art_cur:
                            already_has_artifacts = (await art_cur.fetchone()) is not None
                    except Exception:
                        already_has_artifacts = False

                    if not already_has_artifacts:
                        detected_list = detect_artifacts(full_response, user_message=prompt)
                        for detected in detected_list:
                            art_id = await save_artifact(
                                db, conversation_id, assistant_msg_id, detected
                            )
                            artifacts_list.append({
                                "id": art_id,
                                "type": detected["type"],
                                "title": detected["title"]
                            })

                            await safe_send_json({
                                "type": "artifact",
                                "id": art_id,
                                "artifact_type": detected["type"],
                                "title": detected["title"],
                                "conv_id": conversation_id,
                                "msg_id": assistant_msg_id,
                            })
                finally:
                    await db.close()
            except Exception:
                logger.exception("fusion artifact detect/save failed")

        if judge_partial_timeout:
            message = f"Juiz interrompido no limite de {TIMEOUT_JUIZ}s. Resposta parcial salva."
            if not turn_id:
                # Older clients unlock through the error event rather than an
                # ID-less terminal. New clients rehydrate the persisted partial.
                await safe_send_json({"type": "error", "message": message})
            await _send_terminal(
                build_stream_end_failure(
                    reason="judge_partial_timeout", outcome="timeout", conversation_id=conversation_id,
                    turn_id=turn_id, message=message,
                ),
                outcome="timeout",
                reason="judge_partial_timeout",
            )
            return FusionTurnResult(
                outcome="partial_timeout",
                reason="judge_partial_timeout",
                message_id=assistant_msg_id,
                public_text=full_response,
                judge_model_id=judge_model_id,
                judge_provider_id=judge_provider_id,
                sources=web_search_sources or [],
                positions=proposer_results,
                artifacts=[],
                error_message=message,
                is_partial=True,
            )

        if (
            FUSION_EXACT_CACHE_ENABLED
            and cache_eligible
            and cache_payload is not None
            and full_response
            and not judge_partial_timeout
            and not artifacts_list
            and not any(p.get("was_fallback") for p in proposer_results)
        ):
            try:
                from backend.cache.manager import cache_manager
                await cache_manager.set_exact_fusion(
                    judge_model_id,
                    cache_payload,
                    json.dumps({"public_text": full_response}, ensure_ascii=False),
                    user_id=user_id,
                )
            except Exception:
                logger.debug("fusion exact cache write failed", exc_info=True)

        await _send_terminal(
            build_stream_end_success(
                message_id=assistant_msg_id,
                conversation_id=conversation_id,
                turn_id=turn_id,
                from_cache=False,
                memory_used=provenance_memory_used or None,
                memory_none_relevant=provenance_memory_none_relevant,
                project_sources=provenance_project_sources or None,
                web_search_used=bool(web_search_used),
                web_search_query=web_search_query,
                web_search_sources=web_search_sources or [],
                source_count=len(web_search_sources or []),
                process_steps=process_steps or [],
                final_model_id=judge_model_id,
                final_provider_id=judge_provider_id,
                artifact_id=artifacts_list[0]["id"] if artifacts_list else None,
                artifact_type=artifacts_list[0]["type"] if artifacts_list else None,
                artifact_title=artifacts_list[0]["title"] if artifacts_list else None,
                artifacts=artifacts_list,
            ),
            outcome="success",
            reason="completed",
        )
        return FusionTurnResult(
            outcome="success",
            reason="completed",
            message_id=assistant_msg_id,
            public_text=full_response,
            judge_model_id=judge_model_id,
            judge_provider_id=judge_provider_id,
            sources=web_search_sources or [],
            positions=proposer_results,
            artifacts=artifacts_list,
        )
    except asyncio.CancelledError:
        metrics.terminal_outcome = "cancelled"
        metrics.terminal_reason = "stopped_by_user"
        metrics.terminal_ms = metrics.rel_ms()
        raise
    except Exception:
        logger.exception("Erro crítico no fluxo do Fusion")
        safe_msg = "Erro ao executar o modo Fusion. Tente novamente."
        await _persist_failure_state(status="failed", error_message=safe_msg)
        await safe_send_json({"type": "error", "message": safe_msg, **({"turn_id": turn_id} if turn_id else {})})
        await _send_terminal(
            build_stream_end_failure(
                reason="fusion_error",
                outcome="error",
                conversation_id=conversation_id,
                turn_id=turn_id,
                finish_reason="error",
                message=safe_msg,
            ),
            outcome="error",
            reason="fusion_error",
        )
        return FusionTurnResult(
            outcome="error",
            reason="fusion_error",
            error_message=safe_msg,
        )
    finally:
        reset_current_fusion_metrics(metrics_token)
        metrics.finalize()
