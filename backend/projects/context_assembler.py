"""
Context Assembler — Serviço unificado de montagem de contexto e cálculo de capacidade
para Projetos do NexusLocal (Paridade Claude.ai).

Alimenta TANTO o cálculo da Barra de Capacidade na UI QUANTO a injeção real no prompt:
- Ordem de Precedência Estrita:
    1. Instruções do Projeto
    2. Memória do Projeto
    3. Manifesto de Arquivos Completo (sempre presente para resposta global)
    4. Contexto de Arquivos (Modo Integral se couber, ou Modo RAG com citações [Fonte: ...])
    5. Conversas Irmãs (quando couber)
- Isolamento Absoluto por project_id em todas as consultas SQL e vetoriais.
- Backfill automático de token_count e file_size para registros existentes.
"""

from __future__ import annotations

import os
import re
import json
import uuid
import asyncio
import time
from dataclasses import dataclass, field
from typing import Optional, Any

import aiosqlite

from backend.database import DB_PATH
from backend.logging_config import get_logger
from backend.projects.vector_store import (
    DEFAULT_RETRIEVAL_THRESHOLD,
    DEFAULT_TOP_K,
    _lexical_score,
    search_file_chunks,
)
from backend.projects.indexer import retrieve_related_chats
from backend.projects.history_retrieval import (
    _strip_accents,
    classify_history_intent,
    fetch_sibling_user_questions,
    format_sibling_listing_block,
    get_sibling_chat_coverage,
    search_chat_messages_fallback,
    SiblingListingResult,
)
from backend.projects.context_builder import (
    compute_safe_input_tokens,
    fit_chunks_to_token_budget,
    apply_token_budget,
    DEFAULT_SAFE_INPUT_CAP,
    DEFAULT_MAX_FILE_RAG_TOKENS,
    DEFAULT_MAX_CHAT_RAG_TOKENS,
    _format_chat_block,
    _format_file_block,
)
from backend.orchestration.build_context import BASE_SYSTEM_PROMPT

logger = get_logger(__name__)

# Capacidade base de referência: 128k tokens (131.072)
DEFAULT_PROJECT_CAPACITY = 131072

# Limite máximo de injeção direta integral antes de comutar para RAG (tokens)
DEFAULT_DIRECT_INJECTION_CAP = 32000


def estimate_tokens(text: str) -> int:
    """Estimativa rápida e consistente de tokens (1 token ≈ 4 caracteres)."""
    if not text:
        return 0
    return max(1, len(text) // 4)


def format_bytes(size: int) -> str:
    """Formata bytes para exibição amigável (ex: 2,8 kB, 1,2 MB)."""
    if size < 1024:
        return f"{size} B"
    elif size < 1024 * 1024:
        kb = size / 1024
        return f"{kb:.1f} kB".replace(".", ",")
    else:
        mb = size / (1024 * 1024)
        return f"{mb:.1f} MB".replace(".", ",")


@dataclass
class ProjectContextResult:
    system_content: str
    project_id: str
    instructions_used: bool = False
    memory_project_used: bool = False
    memory_global_used: bool = False
    file_chunks: list[dict] = field(default_factory=list)
    chat_chunks: list[dict] = field(default_factory=list)
    project_sources: list[dict] = field(default_factory=list)
    tokens_est: int = 0
    trimmed: list[str] = field(default_factory=list)
    debug: dict = field(default_factory=dict)
    budget_note: str = ""
    mode: str = "full"  # "full" | "rag"
    manifest_used: bool = True


async def _backfill_file_metadata(db: aiosqlite.Connection, file_row: dict) -> dict:
    """Garante file_size e token_count preenchidos na memória e no banco."""
    file_id = file_row["id"]
    size_bytes = file_row.get("size_bytes") or 0
    file_size = file_row.get("file_size") or size_bytes
    token_count = file_row.get("token_count") or 0
    extracted_text = file_row.get("extracted_text") or ""

    needs_update = False
    if file_size == 0 and size_bytes > 0:
        file_size = size_bytes
        needs_update = True
    if token_count == 0 and extracted_text:
        token_count = estimate_tokens(extracted_text)
        needs_update = True

    if needs_update:
        try:
            await db.execute(
                "UPDATE project_files SET file_size = ?, token_count = ? WHERE id = ?",
                (file_size, token_count, file_id),
            )
            await db.commit()
        except Exception as e:
            logger.warning("[context_assembler] Backfill file update warning: %s", e)

    updated = dict(file_row)
    updated["file_size"] = file_size
    updated["token_count"] = token_count
    return updated


async def calculate_project_capacity(
    project_id: str,
    capacity_limit: int = DEFAULT_PROJECT_CAPACITY,
    db_path: Optional[str] = None,
) -> dict:
    """
    Calcula a capacidade e uso de contexto do projeto.
    Usado tanto pelo endpoint de status para a UI quanto pelo montador de prompt.
    """
    resolved_db = str(db_path or DB_PATH)
    if not project_id:
        return {
            "project_id": "",
            "total_tokens": 0,
            "capacity_limit": capacity_limit,
            "usage_percent": 0.0,
            "mode": "full",
            "is_amber": False,
            "is_rag_active": False,
            "breakdown": {
                "instructions_tokens": 0,
                "memory_tokens": 0,
                "files_tokens": 0,
                "file_count": 0,
            },
            "files_manifest": [],
        }

    async with aiosqlite.connect(resolved_db) as db:
        db.row_factory = aiosqlite.Row

        # 1. Instruções
        async with db.execute(
            "SELECT instructions FROM projects WHERE id = ? AND archived = 0",
            (project_id,),
        ) as cur:
            p_row = await cur.fetchone()
        instructions = (p_row["instructions"] or "") if p_row else ""
        inst_tokens = estimate_tokens(instructions)

        # 2. Memória
        async with db.execute(
            "SELECT summary_text, token_count FROM project_memory WHERE project_id = ?",
            (project_id,),
        ) as cur:
            m_row = await cur.fetchone()
        memory_text = (m_row["summary_text"] or "") if m_row else ""
        mem_tokens = m_row["token_count"] if (m_row and m_row["token_count"]) else estimate_tokens(memory_text)

        # 3. Arquivos (com backfill on-the-fly)
        async with db.execute(
            """SELECT id, filename, mime_type, raw_path, extracted_text, size_bytes,
                      file_size, file_hash, token_count, index_status,
                      version_number, active_version_id
               FROM project_files
               WHERE project_id = ?
               ORDER BY created_at ASC""",
            (project_id,),
        ) as cur:
            f_rows = await cur.fetchall()

        manifest_list = []
        files_tokens = 0
        for r in f_rows:
            f_dict = await _backfill_file_metadata(db, dict(r))
            t_count = f_dict.get("token_count") or 0
            f_size = f_dict.get("file_size") or f_dict.get("size_bytes") or 0
            files_tokens += t_count
            manifest_list.append({
                "id": f_dict["id"],
                "filename": f_dict["filename"],
                "size_bytes": f_size,
                "size_formatted": format_bytes(f_size),
                "token_count": t_count,
                "index_status": f_dict.get("index_status", "ready"),
                "file_hash": f_dict.get("file_hash"),
            })

    total_tokens = inst_tokens + mem_tokens + files_tokens
    usage_percent = round(min(100.0, (total_tokens / max(1, capacity_limit)) * 100), 1)

    # Modo Integral vs RAG:
    # Se os arquivos ultrapassarem a capacidade de injeção direta segura, ativa RAG
    mode = "full"
    if files_tokens > DEFAULT_DIRECT_INJECTION_CAP or total_tokens > capacity_limit:
        mode = "rag"

    is_amber = usage_percent >= 70.0
    is_rag_active = (mode == "rag") or (usage_percent >= 100.0)

    return {
        "project_id": project_id,
        "total_tokens": total_tokens,
        "capacity_limit": capacity_limit,
        "usage_percent": usage_percent,
        "mode": mode,
        "is_amber": is_amber,
        "is_rag_active": is_rag_active,
        "breakdown": {
            "instructions_tokens": inst_tokens,
            "memory_tokens": mem_tokens,
            "files_tokens": files_tokens,
            "file_count": len(manifest_list),
        },
        "files_manifest": manifest_list,
    }


def build_file_manifest(files: list[dict]) -> str:
    """
    Manifesto de Arquivos Sempre Presente:
    Índice compacto com todos os arquivos do projeto (nome, extensão, tamanho, tokens),
    permitindo que o modelo responda perguntas sobre o acervo mesmo em modo RAG.
    """
    if not files:
        return ""

    total_size = sum((f.get("file_size") or f.get("size_bytes") or 0) for f in files)
    total_tokens = sum((f.get("token_count") or 0) for f in files)

    lines = [
        "## Índice do Acervo de Arquivos do Projeto",
        f"Total: {len(files)} arquivo(s) | Tamanho: {format_bytes(total_size)} | ~{total_tokens} tokens",
        "Arquivos disponíveis no workspace deste projeto:",
    ]
    for f in files:
        name = f.get("filename", "desconhecido")
        size = format_bytes(f.get("file_size") or f.get("size_bytes") or 0)
        tok = f.get("token_count", 0)
        status = f.get("index_status", "ready")
        status_note = f" [{status}]" if status not in ("ready", None) else ""
        lines.append(f"- `{name}` ({size}, ~{tok} tokens){status_note}")

    return "\n".join(lines)


async def _record_retrieval_telemetry(
    db_path: str,
    *,
    project_id: str,
    conversation_id: Optional[str],
    search_mode: str,
    candidates_found: int,
    selected_count: int,
    sent_count: int,
    file_candidates_found: int,
    file_sent_count: int,
    trim_reasons: list[str],
    latency_ms: float,
) -> None:
    """Persiste apenas contagens, tempos e motivos de corte (nunca texto do usuário)."""
    try:
        async with aiosqlite.connect(db_path) as db:
            await db.execute(
                """INSERT INTO project_retrieval_telemetry
                   (id, project_id, conversation_id, search_mode,
                    candidates_found, selected_count, sent_count,
                    file_candidates_found, file_sent_count, trim_reasons_json, latency_ms)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    str(uuid.uuid4()),
                    project_id,
                    conversation_id,
                    search_mode,
                    candidates_found,
                    selected_count,
                    sent_count,
                    file_candidates_found,
                    file_sent_count,
                    json.dumps(trim_reasons),
                    round(float(latency_ms), 2),
                ),
            )
            await db.commit()
    except Exception:
        pass


_TASK_PROGRESS_HINT_RE = re.compile(
    r"\b(?:continu(?:e|ar)|retom(?:e|ar)|(?:de\s+)?onde\s+paramos|em\s+que\s+p[eé]|"
    r"pend[eê]ncias?|pr[oó]ximo\s+passo|next\s+step|pending|decis[aã]o|"
    r"decidimos|decidido|etapa|tarefa|anterior|outras?\s+conversas?|"
    r"outros?\s+chats?|status|progresso|where\s+did\s+we|resume)\b",
    re.IGNORECASE,
)


def _format_task_progress_block(rows: list[dict[str, Any]], *, ambiguous_multi: bool) -> str:
    if not rows:
        return ""
    lines = ["## Registro de Progresso das Tarefas no Projeto"]
    if ambiguous_multi:
        lines.append(
            "Há múltiplas tarefas recentes em aberto neste projeto; "
            "confirme qual tarefa retomar caso o pedido esteja ambíguo:"
        )
    for r in rows:
        title = r.get("task_title") or r.get("conversation_title") or "Tarefa"
        date_tag = (r.get("updated_at") or "")[:10]
        lines.append(f"### Tarefa: {title}" + (f" ({date_tag})" if date_tag else ""))
        if r.get("goal"):
            lines.append(f"- Objetivo: {r['goal']}")
        if r.get("relevant_decision"):
            lines.append(f"- Última decisão/correção: {r['relevant_decision']}")
        if r.get("last_confirmed_step"):
            lines.append(f"- Última etapa confirmada: {r['last_confirmed_step']}")
        if r.get("pending_item"):
            lines.append(f"- Pendência / próximo passo: {r['pending_item']}")
    return "\n".join(lines)


async def _load_relevant_task_progress(
    db_path: str,
    *,
    project_id: str,
    user_id: Optional[str],
    query: str,
    exclude_conversation_id: Optional[str],
    history_intent: dict[str, Any],
) -> tuple[list[dict[str, Any]], bool]:
    """
    Carrega registros compactos de progresso (`project_task_progress`) verificando:
    - vínculo atual do chat ao projeto (`c.project_id = ptp.project_id`, `p.archived = 0`)
    - dono (`c.user_id = ?`)
    - existência vigente das mensagens-fonte (`messages`)
    """
    if not project_id or not user_id:
        return [], False
    if history_intent.get("is_listing"):
        return [], False

    norm_query = _strip_accents(query or "")
    is_resumption_or_hint = bool(
        history_intent.get("history_requested")
        or history_intent.get("is_resumption")
        or _TASK_PROGRESS_HINT_RE.search(norm_query)
    )

    try:
        async with aiosqlite.connect(db_path, timeout=5.0) as db:
            db.row_factory = aiosqlite.Row
            sql = """
                SELECT ptp.*, c.title AS conversation_title
                FROM project_task_progress ptp
                JOIN conversations c ON c.id = ptp.conversation_id
                JOIN projects p ON p.id = ptp.project_id
                WHERE ptp.project_id = ?
                  AND c.project_id = ptp.project_id
                  AND c.user_id = ?
                  AND COALESCE(p.archived, 0) = 0
                  AND ptp.invalidated_at IS NULL
            """
            params: list[Any] = [project_id, user_id]
            if exclude_conversation_id:
                sql += " AND ptp.conversation_id != ?"
                params.append(exclude_conversation_id)
            sql += " ORDER BY ptp.updated_at DESC LIMIT 8"

            async with db.execute(sql, params) as cur:
                candidates = [dict(r) for r in await cur.fetchall()]

            if not candidates:
                return [], False

            valid_rows: list[dict[str, Any]] = []
            for row in candidates:
                try:
                    raw_ids = json.loads(row.get("source_message_ids") or "[]")
                except Exception:
                    raw_ids = []
                msg_ids = [str(m) for m in raw_ids if m]
                verified_id: Optional[str] = None
                if msg_ids:
                    placeholders = ",".join("?" for _ in msg_ids)
                    try:
                        async with db.execute(
                            f"""SELECT id, COALESCE(memory_eligible, 1), COALESCE(kind, '')
                                FROM messages
                                WHERE conversation_id = ? AND id IN ({placeholders})""",
                            [row["conversation_id"], *msg_ids],
                        ) as mcur:
                            eligible_rows = [
                                str(r[0])
                                for r in await mcur.fetchall()
                                if (1 if r[1] is None else int(r[1])) != 0 and str(r[2] or "") != "proactive"
                            ]
                    except Exception:
                        async with db.execute(
                            f"SELECT id FROM messages WHERE conversation_id = ? AND id IN ({placeholders}) LIMIT 1",
                            [row["conversation_id"], *msg_ids],
                        ) as mcur:
                            mrow = await mcur.fetchone()
                        eligible_rows = [str(mrow[0])] if mrow else []
                    if not eligible_rows:
                        continue
                    verified_id = eligible_rows[0]
                else:
                    try:
                        async with db.execute(
                            """SELECT id FROM messages
                               WHERE conversation_id = ? AND COALESCE(memory_eligible, 1) <> 0
                                 AND COALESCE(kind, '') <> 'proactive'
                               ORDER BY rowid DESC LIMIT 1""",
                            (row["conversation_id"],),
                        ) as mcur:
                            mrow = await mcur.fetchone()
                    except Exception:
                        async with db.execute(
                            "SELECT id FROM messages WHERE conversation_id = ? ORDER BY rowid DESC LIMIT 1",
                            (row["conversation_id"],),
                        ) as mcur:
                            mrow = await mcur.fetchone()
                    if not mrow:
                        continue
                    verified_id = str(mrow[0])

                row["verified_message_id"] = verified_id
                haystack = " ".join(
                    str(row.get(k) or "")
                    for k in ("task_title", "goal", "relevant_decision", "last_confirmed_step", "pending_item")
                )
                row["_score"] = _lexical_score(query or "", haystack)
                valid_rows.append(row)

    except Exception:
        return [], False

    if not valid_rows:
        return [], False

    scored = [r for r in valid_rows if r["_score"] >= 0.15]
    if scored:
        scored.sort(key=lambda r: (r["_score"], r.get("updated_at") or ""), reverse=True)
        top = scored[:2]
        # Só marca ambiguidade se o pedido é retomada genérica com empate muito próximo entre tarefas distintas
        ambiguous = (
            is_resumption_or_hint
            and len(scored) > 1
            and abs(scored[0]["_score"] - scored[1]["_score"]) < 0.05
            and len((query or "").split()) <= 4
        )
        return top, ambiguous

    if is_resumption_or_hint:
        valid_rows.sort(key=lambda r: (r.get("updated_at") or ""), reverse=True)
        top = valid_rows[:2]
        return top, len(valid_rows) > 1

    return [], False


def _trim_listing_to_budget(listing: SiblingListingResult, budget_tokens: int) -> tuple[SiblingListingResult, bool]:
    """Reduz a janela da listagem por item inteiro para caber no orçamento sem duplicatas."""
    if listing.status_label != "ok" or not listing.items:
        return listing, False
    full_block = format_sibling_listing_block(listing)
    if estimate_tokens(full_block) <= budget_tokens:
        return listing, False

    items = list(listing.items)
    while len(items) > 1:
        items.pop()
        by_conv: dict[str, dict[str, Any]] = {}
        for it in items:
            cid = it["conversation_id"]
            if cid not in by_conv:
                by_conv[cid] = {
                    "conversation_id": cid,
                    "conversation_title": it["conversation_title"],
                    "items": [],
                }
            by_conv[cid]["items"].append(it)
        candidate = SiblingListingResult(
            total_questions=listing.total_questions,
            total_conversations=listing.total_conversations,
            shown_count=len(items),
            offset=listing.offset,
            has_more=(listing.offset + len(items)) < listing.total_questions,
            next_offset=listing.offset + len(items),
            items=items,
            grouped_conversations=list(by_conv.values()),
            status_label="ok",
        )
        if estimate_tokens(format_sibling_listing_block(candidate)) <= budget_tokens:
            return candidate, True

    # Mantém ao menos 1 item se couber minimamente
    by_conv_one: dict[str, dict[str, Any]] = {}
    first = items[0]
    by_conv_one[first["conversation_id"]] = {
        "conversation_id": first["conversation_id"],
        "conversation_title": first["conversation_title"],
        "items": [first],
    }
    return SiblingListingResult(
        total_questions=listing.total_questions,
        total_conversations=listing.total_conversations,
        shown_count=1,
        offset=listing.offset,
        has_more=(listing.offset + 1) < listing.total_questions,
        next_offset=listing.offset + 1,
        items=[first],
        grouped_conversations=list(by_conv_one.values()),
        status_label="ok",
    ), True


async def assemble_project_context(
    project_id: str,
    query: str = "",
    exclude_conversation_id: Optional[str] = None,
    context_window: int = 8192,
    reserve_for_history: int = 1500,
    reserve_for_response: int = 1024,
    safe_input_tokens: Optional[int] = None,
    base_system: str = "",
    extra_system_suffix: str = "",
    known_tpm: Optional[int] = None,
    provider_id: Optional[str] = None,
    request_context: Optional[Any] = None,
    include_debug: bool = False,
    db_path: Optional[str] = None,
    user_id: Optional[str] = None,
    conversation_history: Optional[list[dict[str, Any]]] = None,
    exclude_message_id: Optional[str] = None,
) -> ProjectContextResult:
    """
    Montador de Contexto Único:
    Ordem Estrita:
      1. Instruções do Projeto
      2. Memória do Projeto
      3. Manifesto de Arquivos (sempre presente)
      4. Conteúdo de Arquivos (Integral no modo 'full' OU Chunks RAG com [Fonte: ...] no modo 'rag')
      5. Conversas Irmãs (quando couber, ou priorizado quando a consulta pede histórico)
    """
    db_path = str(db_path or DB_PATH)
    t_assemble_start = time.perf_counter()
    fallback_system = (base_system or BASE_SYSTEM_PROMPT)
    if extra_system_suffix and extra_system_suffix.strip():
        fallback_system = f"{fallback_system}\n\n{extra_system_suffix.strip()}"

    if not project_id:
        return ProjectContextResult(
            system_content=fallback_system,
            project_id="",
            tokens_est=estimate_tokens(fallback_system),
        )

    # 1. Carrega dados do projeto garantindo isolamento por project_id (e user_id quando informado)
    async with aiosqlite.connect(db_path) as db:
        db.row_factory = aiosqlite.Row
        if user_id is not None:
            async with db.execute(
                """SELECT id, name, description, instructions, model_default,
                          retrieval_top_k, retrieval_threshold
                   FROM projects WHERE id = ? AND user_id = ? AND archived = 0""",
                (project_id, user_id),
            ) as cur:
                p_row = await cur.fetchone()
        else:
            async with db.execute(
                """SELECT id, name, description, instructions, model_default,
                          retrieval_top_k, retrieval_threshold
                   FROM projects WHERE id = ? AND archived = 0""",
                (project_id,),
            ) as cur:
                p_row = await cur.fetchone()
        project = dict(p_row) if p_row else None

        if not project:
            return ProjectContextResult(
                system_content=fallback_system,
                project_id=project_id,
                tokens_est=estimate_tokens(fallback_system),
            )

        # Memória do projeto
        async with db.execute(
            "SELECT summary_text, token_count FROM project_memory WHERE project_id = ?",
            (project_id,),
        ) as cur:
            m_row = await cur.fetchone()
        memory_text = (m_row["summary_text"] or "") if m_row else ""

        # Arquivos do projeto
        try:
            async with db.execute(
                """SELECT id, filename, mime_type, raw_path, extracted_text, size_bytes,
                          file_size, file_hash, token_count, index_status,
                          version_number, active_version_id
                   FROM project_files
                   WHERE project_id = ?
                   ORDER BY created_at ASC""",
                (project_id,),
            ) as cur:
                f_rows = await cur.fetchall()
        except Exception:
            async with db.execute(
                """SELECT id, filename, mime_type, raw_path, extracted_text, size_bytes,
                          file_size, file_hash, token_count, index_status
                   FROM project_files
                   WHERE project_id = ?
                   ORDER BY created_at ASC""",
                (project_id,),
            ) as cur:
                f_rows = await cur.fetchall()

        project_files = []
        for r in f_rows:
            f_backfilled = await _backfill_file_metadata(db, dict(r))
            project_files.append(f_backfilled)

    # 2. Orçamento seguro de tokens
    safe_total = safe_input_tokens or compute_safe_input_tokens(
        context_window,
        known_tpm=known_tpm,
        provider_id=provider_id,
        hard_cap=DEFAULT_SAFE_INPUT_CAP,
    )

    effective_base_system = base_system or BASE_SYSTEM_PROMPT
    available_for_context = max(
        1024,
        safe_total - reserve_for_history - reserve_for_response - estimate_tokens(effective_base_system)
    )

    instructions = (project.get("instructions") or "").strip()
    inst_tokens = estimate_tokens(instructions)
    mem_tokens = estimate_tokens(memory_text)

    # Classifica se a pergunta pede listagem ou busca explícita no histórico de conversas do projeto
    history_intent = classify_history_intent(query, conversation_history)
    history_requested = bool(history_intent["history_requested"])

    # Se a consulta pede explicitamente histórico, reserva espaço prioritário para as fontes do histórico
    reserved_chat_tokens = (
        max(600, min(available_for_context // 2, 2400))
        if history_requested
        else 0
    )

    # Orçamento restante para arquivos
    files_budget = max(400, available_for_context - inst_tokens - mem_tokens - reserved_chat_tokens)

    # 3. Decisão: Modo Integral (Full) vs. Modo Recuperação (RAG)
    total_files_tokens = sum((f.get("token_count") or 0) for f in project_files)
    ready_files = [
        f for f in project_files
        if f.get("extracted_text") and (f.get("extracted_text") or "").strip()
    ]

    mode = "full"
    if total_files_tokens > files_budget or total_files_tokens > DEFAULT_DIRECT_INJECTION_CAP:
        mode = "rag"

    # Se não houver arquivos ou se nenhum tiver texto extraído, mantém full (sem RAG forçado)
    if not ready_files:
        mode = "full"

    file_content_block = ""
    trimmed: list[str] = []
    budget_notes: list[str] = []
    file_candidates_found = len(ready_files) if mode == "full" else 0
    chat_candidates_found = 0
    chat_selected_count = 0
    chat_search_mode = "none"
    chat_status_note = ""
    listing_result: Optional[SiblingListingResult] = None

    async def retrieve_file_context() -> list[dict]:
        nonlocal file_candidates_found
        if mode != "rag" or not ready_files:
            return []

        t0 = time.perf_counter()
        top_k = project.get("retrieval_top_k") or DEFAULT_TOP_K
        threshold = project.get("retrieval_threshold") or DEFAULT_RETRIEVAL_THRESHOLD
        p_name = project.get("name") or ""
        p_desc = project.get("description") or ""
        enriched_query = query or ""
        if p_name or p_desc:
            enriched_query = f"{p_name}: {p_desc} — {query}".strip()

        try:
            hits = await search_file_chunks(
                project_id,
                enriched_query,
                top_k=top_k,
                threshold=threshold,
                request_context=request_context,
            )
            if not hits and threshold > 0.28:
                hits = await search_file_chunks(
                    project_id,
                    enriched_query,
                    top_k=top_k,
                    threshold=max(0.28, threshold * 0.55),
                    request_context=request_context,
                )
            file_candidates_found = len(hits)
            return hits
        except Exception as e:
            logger.error("[context_assembler] RAG file retrieval error:", exc_info=e)
            return []
        finally:
            if request_context and hasattr(request_context, "record_phase"):
                request_context.record_phase("project_file_rag", t0)

    async def retrieve_chat_context() -> list[dict]:
        nonlocal chat_candidates_found, chat_search_mode, chat_status_note, listing_result
        if not query or not query.strip():
            return []
        t0 = time.perf_counter()
        try:
            if history_intent["is_listing"]:
                chat_search_mode = "listing_db"
                listing_result = await fetch_sibling_user_questions(
                    project_id,
                    user_id,
                    exclude_conversation_id=exclude_conversation_id,
                    exclude_message_id=exclude_message_id,
                    offset=history_intent["offset"],
                    limit=20,
                    db_path=db_path,
                )
                chat_candidates_found = listing_result.total_questions
                return [
                    {
                        "id": f"listing-{it['message_id']}",
                        "message_id": it["message_id"],
                        "conversation_id": it["conversation_id"],
                        "conversation_title": it["conversation_title"],
                        "author_role": it["author_role"],
                        "utterance_kind": it["utterance_kind"],
                        "created_at": it["created_at"],
                        "chunk_text": it["content"],
                        "score": 1.0,
                        "source": "listing_db",
                    }
                    for it in listing_result.items
                ]

            coverage = await get_sibling_chat_coverage(
                project_id,
                user_id,
                exclude_conversation_id=exclude_conversation_id,
                db_path=db_path,
            )
            vector_hits = await retrieve_related_chats(
                query,
                project_id,
                exclude_conversation_id=exclude_conversation_id,
                top_k=5 if history_requested else 3,
                threshold=0.32 if history_requested else 0.38,
                request_context=request_context,
                user_id=user_id,
            )
            if vector_hits and coverage["is_index_complete"]:
                chat_search_mode = "vector"
                chat_candidates_found = len(vector_hits)
                return vector_hits

            if coverage["sibling_conversations"] == 0 and not vector_hits:
                chat_search_mode = "empty_scope"
                if history_requested:
                    chat_status_note = "não há outras conversas vinculadas a este projeto."
                return []

            # Fallback textual no mesmo escopo se vetores faltarem, estiverem incompletos ou vazios
            is_resumption_query = bool(history_intent.get("is_resumption") or history_intent.get("is_continuation"))
            lexical_hits = await search_chat_messages_fallback(
                project_id,
                query,
                user_id=user_id,
                exclude_conversation_id=exclude_conversation_id,
                exclude_message_id=exclude_message_id,
                top_k=6 if history_requested else 4,
                include_recent_if_no_match=is_resumption_query or bool(history_intent.get("mode") == "thematic_history"),
                db_path=db_path,
            )
            if vector_hits or lexical_hits:
                merged: list[dict] = []
                seen_keys: set[tuple[str, str]] = set()
                for h in [*vector_hits, *lexical_hits]:
                    key = (str(h.get("conversation_id") or ""), str(h.get("message_id") or h.get("id") or ""))
                    if key in seen_keys:
                        continue
                    seen_keys.add(key)
                    merged.append(h)
                merged.sort(key=lambda x: (x.get("created_at") or "", str(x.get("id") or "")))
                if not coverage["is_index_complete"] or not vector_hits:
                    chat_search_mode = "lexical_fallback"
                    if history_requested:
                        chat_status_note = "busca parcial (índice vetorial indisponível ou incompleto; usando busca textual direta nas mensagens)."
                else:
                    chat_search_mode = "vector"
                chat_candidates_found = len(merged)
                return merged

            chat_search_mode = "lexical_fallback" if not coverage["is_index_complete"] else "vector"
            if history_requested:
                if not coverage["is_index_complete"]:
                    chat_status_note = "busca parcial: nenhuma correspondência encontrada na busca textual disponível."
                else:
                    chat_status_note = "nenhuma correspondência encontrada nas outras conversas deste projeto."
            return []
        except Exception as e:
            logger.warning("[context_assembler] Related chats retrieval warning: %s", e)
            return []
        finally:
            if request_context and hasattr(request_context, "record_phase"):
                request_context.record_phase("project_chat_rag", t0)

    # RAG de arquivos e conversas irmãs não dependem um do outro.
    file_res, chat_res, progress_res = await asyncio.gather(
        retrieve_file_context(),
        retrieve_chat_context(),
        _load_relevant_task_progress(
            db_path,
            project_id=project_id,
            user_id=user_id,
            query=query or "",
            exclude_conversation_id=exclude_conversation_id,
            history_intent=history_intent,
        ),
        return_exceptions=True,
    )
    for res in (file_res, chat_res, progress_res):
        if isinstance(res, BaseException) and not isinstance(res, Exception):
            raise res
    file_hits = [] if isinstance(file_res, Exception) else (file_res or [])
    chat_hits = [] if isinstance(chat_res, Exception) else (chat_res or [])
    if isinstance(progress_res, Exception):
        progress_rows, progress_ambiguous = [], False
    else:
        progress_rows, progress_ambiguous = progress_res

    # 4. Montagem das seções
    # Manifesto compacto de arquivos sempre presente
    manifest_md = build_file_manifest(project_files)
    full_mode_files: list[dict] = []

    if mode == "full" and ready_files:
        # MODO INTEGRAL: Injeta todo o conteúdo extraído de cada arquivo pronto
        file_blocks = []
        for f in ready_files:
            fname = f.get("filename", "documento")
            content = (f.get("extracted_text") or "").strip()
            file_blocks.append(f"### Arquivo: `{fname}`\n```\n{content}\n```")
            full_mode_files.append(f)

        file_content_block = (
            "\n\n## Conteúdo Integral dos Arquivos do Projeto\n"
            "O acervo completo dos arquivos deste projeto está disponível abaixo para consulta direta:\n\n"
            + "\n\n---\n\n".join(file_blocks)
        )
    elif mode == "rag" and ready_files:
        # MODO RECUPERAÇÃO (RAG): Busca vetorial híbrida / lexical
        rag_tokens_budget = min(files_budget, DEFAULT_MAX_FILE_RAG_TOKENS)
        file_hits, f_trunc = fit_chunks_to_token_budget(file_hits, rag_tokens_budget)
        if f_trunc:
            trimmed.append("files:rag_fitted")

        if file_hits:
            file_content_block = "\n\n" + _format_file_block(file_hits)
        else:
            file_content_block = (
                "\n\n## Modo Recuperação (RAG) Ativo\n"
                "Os arquivos do projeto estão indexados. Nenhuma seção específica obteve correspondência alta com a mensagem atual, "
                "mas o acervo completo está listado no Índice acima."
            )

    chat_content_block = ""
    if listing_result is not None:
        listing_budget = reserved_chat_tokens or DEFAULT_MAX_CHAT_RAG_TOKENS
        listing_result, l_trunc = _trim_listing_to_budget(listing_result, listing_budget)
        if l_trunc:
            trimmed.append("chats:listing_paginated")
        allowed_msg_ids = {it["message_id"] for it in listing_result.items}
        chat_hits = [c for c in chat_hits if c.get("message_id") in allowed_msg_ids]
        chat_selected_count = len(chat_hits)
        chat_content_block = "\n\n" + format_sibling_listing_block(listing_result)
    else:
        chat_budget = reserved_chat_tokens if history_requested else DEFAULT_MAX_CHAT_RAG_TOKENS
        chat_hits, c_trunc = fit_chunks_to_token_budget(chat_hits, chat_budget)
        if c_trunc:
            trimmed.append("chats:fitted")
        chat_selected_count = len(chat_hits)
        if chat_hits or chat_status_note:
            chat_content_block = "\n\n" + _format_chat_block(chat_hits, status_note=chat_status_note)

    # 5. Montagem com Ordem Estrita de Precedência
    instructions_block = (
        f"\n\n## Instruções do Projeto «{project.get('name', '')}»\n{instructions}"
        if instructions
        else ""
    )

    memory_block = (
        f"\n\n## Memória do Projeto\n{memory_text.strip()}"
        if memory_text and memory_text.strip()
        else ""
    )

    progress_md = _format_task_progress_block(progress_rows, ambiguous_multi=progress_ambiguous)
    progress_block = f"\n\n{progress_md}" if progress_md else ""

    manifest_block = f"\n\n{manifest_md}" if manifest_md else ""

    parts = {
        "system": effective_base_system,
        "instructions": instructions_block,
        "memory": memory_block,
        "progress": progress_block,
        "manifest": manifest_block,
        "files": file_content_block,
        "related_chats": chat_content_block,
        "extra": extra_system_suffix or "",
    }

    drop_order = (
        ["files", "manifest", "related_chats", "memory", "progress"]
        if history_requested
        else ["related_chats", "files", "manifest", "memory", "progress"]
    )

    trimmed_parts, dropped = apply_token_budget(
        parts,
        budget_tokens=available_for_context + estimate_tokens(effective_base_system),
        drop_order=drop_order,
    )
    trimmed.extend(dropped)

    # Se uma fonte caiu na poda final, removê-la também da lista exposta ao modelo e ao usuário!
    if "progress" in dropped:
        progress_rows = []
    if "related_chats" in dropped:
        chat_hits = []
        budget_notes.append("Histórico de conversas irmãs omitido por orçamento de tokens.")
    if "files" in dropped:
        file_hits = []
        full_mode_files = []
        budget_notes.append("Conteúdo de arquivos omitido por orçamento de tokens.")

    system_content = "".join([
        trimmed_parts["system"],
        trimmed_parts["instructions"],
        trimmed_parts["memory"],
        trimmed_parts["progress"],
        trimmed_parts["manifest"],
        trimmed_parts["files"],
        trimmed_parts["related_chats"],
        trimmed_parts["extra"],
    ])

    tokens_est = estimate_tokens(system_content)

    # Constrói proveniência verificável APENAS das fontes que realmente sobreviveram à poda
    project_sources: list[dict] = []
    if mode == "full":
        for f in full_mode_files:
            project_sources.append({
                "id": f"file:{f['id']}",
                "kind": "file",
                "title": f.get("filename") or "arquivo",
                "file_id": f["id"],
                "filename": f.get("filename") or "arquivo",
                "version_id": f.get("active_version_id"),
                "version_number": f.get("version_number") or 1,
                "locator": None,
                "snippet": (f.get("extracted_text") or "")[:180],
                "mode": "full",
            })
    else:
        for c in file_hits:
            project_sources.append({
                "id": f"filechunk:{c.get('id') or c.get('file_id')}",
                "kind": "file",
                "title": c.get("filename") or "arquivo",
                "file_id": c.get("file_id"),
                "filename": c.get("filename") or "arquivo",
                "version_id": c.get("version_id"),
                "version_number": c.get("version_number") or 1,
                "locator": c.get("locator"),
                "snippet": (c.get("chunk_text") or "")[:180],
                "mode": "rag",
            })

    for c in chat_hits:
        project_sources.append({
            "id": f"chat:{c.get('message_id') or c.get('id')}",
            "kind": "chat",
            "title": c.get("conversation_title") or "Conversa do projeto",
            "conversation_id": c.get("conversation_id"),
            "conversation_title": c.get("conversation_title") or "Conversa do projeto",
            "message_id": c.get("message_id"),
            "author_role": c.get("author_role") or "user",
            "created_at": c.get("created_at"),
            "snippet": (c.get("chunk_text") or "")[:180],
            "mode": c.get("source") or chat_search_mode,
        })

    for pr in progress_rows:
        snippet_parts = [
            pr.get("relevant_decision") or "",
            pr.get("pending_item") or "",
            pr.get("last_confirmed_step") or "",
        ]
        project_sources.append({
            "id": f"progress:{pr.get('conversation_id')}",
            "kind": "chat",
            "title": pr.get("task_title") or pr.get("conversation_title") or "Tarefa do projeto",
            "conversation_id": pr.get("conversation_id"),
            "conversation_title": pr.get("conversation_title") or pr.get("task_title") or "Tarefa do projeto",
            "message_id": pr.get("verified_message_id"),
            "author_role": "assistant",
            "created_at": pr.get("updated_at"),
            "snippet": " | ".join(s for s in snippet_parts if s)[:180],
            "mode": "task_progress",
        })

    latency_ms = (time.perf_counter() - t_assemble_start) * 1000.0
    file_sent_count = len(full_mode_files) if mode == "full" else len(file_hits)

    # Logs operacionais: apenas contagens, tempos e motivos de corte (jamais texto do usuário)
    logger.info(
        "[projects.context] project=%s mode=%s chat_mode=%s chat_candidates=%d chat_selected=%d chat_sent=%d file_candidates=%d file_sent=%d trimmed=%s latency_ms=%.1f",
        project_id,
        mode,
        chat_search_mode,
        chat_candidates_found,
        chat_selected_count,
        len(chat_hits),
        file_candidates_found,
        file_sent_count,
        trimmed,
        latency_ms,
    )
    await _record_retrieval_telemetry(
        db_path,
        project_id=project_id,
        conversation_id=exclude_conversation_id,
        search_mode=chat_search_mode,
        candidates_found=chat_candidates_found,
        selected_count=chat_selected_count,
        sent_count=len(chat_hits),
        file_candidates_found=file_candidates_found,
        file_sent_count=file_sent_count,
        trim_reasons=trimmed,
        latency_ms=latency_ms,
    )

    debug_info = {
        "project_id": project_id,
        "project_name": project.get("name"),
        "mode": mode,
        "chat_search_mode": chat_search_mode,
        "history_requested": history_requested,
        "safe_input_tokens": safe_total,
        "available_for_context": available_for_context,
        "total_files_tokens": total_files_tokens,
        "instructions_tokens": inst_tokens,
        "memory_tokens": mem_tokens,
        "files_count": len(project_files),
        "file_candidates_found": file_candidates_found,
        "file_hits_count": file_sent_count,
        "chat_candidates_found": chat_candidates_found,
        "chat_selected_count": chat_selected_count,
        "chat_hits_count": len(chat_hits),
        "tokens_est": tokens_est,
        "trimmed": trimmed,
        "latency_ms": round(latency_ms, 2),
    }

    return ProjectContextResult(
        system_content=system_content,
        project_id=project_id,
        instructions_used=bool(instructions),
        memory_project_used=bool(memory_text.strip()),
        memory_global_used=False,
        file_chunks=file_hits,
        chat_chunks=chat_hits,
        project_sources=project_sources,
        tokens_est=tokens_est,
        trimmed=trimmed,
        debug=debug_info,
        budget_note=" ".join(budget_notes),
        mode=mode,
        manifest_used=bool(manifest_md),
    )
