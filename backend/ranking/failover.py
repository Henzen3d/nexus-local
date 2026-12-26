"""
backend/ranking/failover.py
Núcleo do sistema de cascata de failover do NexusLocal.

Fluxo de resolução (chamado antes de cada request de chat):
  1. Verifica quota do modelo solicitado.
  2. Se disponível → retorna sem failover.
  3. Tier 1 → tenta irmãos da mesma família, em fallback_order crescente.
  4. Tier 2 → família inteira esgotada; tenta o melhor do ranking geral
             excluindo membros da mesma família.
  5. Se tudo estiver esgotado → levanta NoAvailableModelError.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Optional

import aiosqlite

from .quota import get_quota_status
from backend.ranking.availability import USABLE_KEY_CONDITION_SQL, is_free_model, load_hide_unconfirmed_flag

logger = logging.getLogger("nexuslocal.ranking.failover")

from backend.ranking.canonical import (
    canonical_model_id,
    extract_family_from_canonical,
)


def _usable_key_clause(user_id: Optional[str]) -> tuple[str, list[Any], str]:
    """Gera cláusula SQL, parâmetros e join para validar se o provedor possui credenciais ativas."""
    if user_id:
        join_keys = "LEFT JOIN user_api_keys k ON k.provider_id = p.id AND k.user_id = ?"
        clause = f"({USABLE_KEY_CONDITION_SQL})"
        params = [user_id]
    else:
        join_keys = ""
        clause = "1=1"
        params = []
    return clause, params, join_keys


class NoAvailableModelError(Exception):
    """Levantado quando nenhum modelo disponível pode ser encontrado."""
    pass


@dataclass
class ResolvedModel:
    """Resultado da resolução com ou sem failover."""
    model_id: str
    provider_id: str
    display_name: str
    was_failover: bool
    original_model_id: str
    failover_reason: Optional[str] = None  # 'rate_limit' | 'error' | None
    family_id: Optional[str] = None


@dataclass(frozen=True)
class FallbackRequirements:
    policy: str
    min_context_length: int
    requires_vision: bool = False


async def _fallback_model_pools(
    db: aiosqlite.Connection, requirements: FallbackRequirements,
) -> tuple[set[str], ...]:
    from backend.ranking.model_profile import profile_model

    hide_unconfirmed = await load_hide_unconfirmed_flag(db)
    free: set[str] = set()
    paid: set[str] = set()
    async with db.execute("""
        SELECT m.id, p.id, m.name, m.context_length, m.supports_vision,
               m.confirmed_free, p.is_free, p.is_local
        FROM models m JOIN providers p ON p.id = m.provider_id
    """) as cur:
        rows = await cur.fetchall()
    for mid, pid, name, context, vision, confirmed, provider_free, local in rows:
        if hide_unconfirmed and provider_free and not confirmed:
            continue
        if (context or 8192) < requirements.min_context_length:
            continue
        profile = profile_model(mid, name or "", pid, supports_vision=vision)
        if not profile.is_chat_capable or (requirements.requires_vision and not profile.is_vision):
            continue
        bucket = free if is_free_model(pid, confirmed, provider_free, local) else paid
        bucket.add(mid)
    if requirements.policy == "economical_free":
        return free, paid
    return (free | paid,)


async def _get_provider_id(model_id: str, db: aiosqlite.Connection) -> str:
    """Busca o provider_id de um modelo no banco."""
    async with db.execute(
        "SELECT provider_id FROM models WHERE id = ?", (model_id,)
    ) as cur:
        row = await cur.fetchone()
    if not row:
        raise ValueError(f"Modelo '{model_id}' não encontrado no banco.")
    return row[0]


async def _get_display_name(model_id: str, db: aiosqlite.Connection) -> str:
    """Busca o display_name de um modelo no banco."""
    async with db.execute(
        "SELECT display_name FROM models WHERE id = ?", (model_id,)
    ) as cur:
        row = await cur.fetchone()
    return row[0] if row else model_id


async def _get_family_for_model(
    model_id: str,
    db: aiosqlite.Connection,
    user_id: Optional[str] = None,
) -> Optional[tuple[str, list[tuple[str, str, int]]]]:
    """
    Retorna (family_id, [(model_id, provider_id, fallback_order), ...])
    ordenado por fallback_order ASC, ou None se o modelo não pertence a nenhuma família.
    Garante que tanto o modelo (m.enabled = 1) quanto o provedor (p.enabled = 1) estejam ativos
    e que o provedor possua credenciais utilizáveis.
    Utiliza canonical_model_id para suportar correspondência flexível com prefixos e sufixos.
    """
    family_id: Optional[str] = None

    # 1. Busca exata por model_id na tabela model_family_members
    async with db.execute(
        "SELECT family_id FROM model_family_members WHERE model_id = ?",
        (model_id,)
    ) as cur:
        row = await cur.fetchone()
    if row and row[0]:
        family_id = row[0]

    target_canon = canonical_model_id(model_id)

    # 2. Se não encontrou exato, tenta matching canônico contra os membros cadastrados
    if not family_id:
        async with db.execute("SELECT family_id, model_id FROM model_family_members") as cur:
            all_members = await cur.fetchall()
        for fid, mid in all_members:
            if canonical_model_id(mid) == target_canon:
                family_id = fid
                break

    # 3. Se ainda não encontrou, tenta matching com as famílias cadastradas (model_families)
    if not family_id:
        async with db.execute("SELECT id FROM model_families") as cur:
            all_fams = await cur.fetchall()
        for (fid,) in all_fams:
            fid_norm = fid.lower().strip()
            if (
                fid_norm == target_canon
                or target_canon.startswith(f"{fid_norm}-")
                or target_canon.startswith(f"{fid_norm}_")
                or target_canon.startswith(f"{fid_norm}/")
                or fid_norm in target_canon
            ):
                async with db.execute("SELECT 1 FROM model_family_members WHERE family_id = ? LIMIT 1", (fid,)) as mcur:
                    if await mcur.fetchone():
                        family_id = fid
                        break

    if not family_id:
        return None

    key_clause, _, join_keys = _usable_key_clause(user_id)
    owner_clause = "(p.owner_user_id IS NULL OR p.owner_user_id = ?)" if user_id else "p.owner_user_id IS NULL"
    owner_params = [user_id] if user_id else []
    query_params = [user_id, user_id] + ([user_id] if user_id else []) + [family_id] + owner_params

    # Busca todos os membros da família cujo modelo e provedor estejam habilitados e utilizáveis
    members = []
    try:
        async with db.execute(
            f"""
            SELECT mfm.model_id, m.provider_id, mfm.fallback_order
            FROM model_family_members mfm
            JOIN models m ON m.id = mfm.model_id
            JOIN providers p ON p.id = m.provider_id
            LEFT JOIN user_provider_settings ups ON ups.provider_id = p.id AND ups.user_id = ?
            LEFT JOIN user_model_settings ums ON ums.model_id = m.id AND ums.user_id = ?
            {join_keys}
            WHERE mfm.family_id = ?
              AND {owner_clause}
              AND COALESCE(ums.enabled, m.enabled) = 1
              AND COALESCE(ups.enabled, p.enabled) = 1
              AND {key_clause}
            ORDER BY mfm.fallback_order ASC
            """,
            tuple(query_params),
        ) as cur:
            raw_members = await cur.fetchall()
            if raw_members:
                members = [(r[0], r[1], r[2]) for r in raw_members]
    except Exception as e:
        try:
            async with db.execute(
                f"""
                SELECT mfm.model_id, m.provider_id, mfm.fallback_order
                FROM model_family_members mfm
                JOIN models m ON m.id = mfm.model_id
                JOIN providers p ON p.id = m.provider_id
                {join_keys}
                WHERE mfm.family_id = ?
                  AND m.enabled = 1
                  AND p.enabled = 1
                  AND {key_clause}
                ORDER BY mfm.fallback_order ASC
                """,
                tuple(([user_id] if user_id else []) + [family_id]),
            ) as cur:
                raw_members = await cur.fetchall()
                if raw_members:
                    members = [(r[0], r[1], r[2]) for r in raw_members]
        except Exception:
            logger.debug("[_get_family_for_model] Erro ao consultar model_family_members: %s", e)

    # Se não encontrou membros diretamente (ex: IDs com prefixos divergentes)
    if not members:
        try:
            async with db.execute(
                "SELECT model_id, fallback_order FROM model_family_members WHERE family_id = ? ORDER BY fallback_order ASC",
                (family_id,)
            ) as cur:
                mfm_rows = await cur.fetchall()
            if mfm_rows:
                async with db.execute(
                    f"""
                    SELECT m.id, m.provider_id
                    FROM models m
                    JOIN providers p ON p.id = m.provider_id
                    {join_keys}
                    WHERE m.enabled = 1 AND p.enabled = 1 AND {owner_clause} AND {key_clause}
                    """,
                    tuple(([user_id] if user_id else []) + owner_params)
                ) as cur:
                    active_db_models = await cur.fetchall()
                active_by_canon = {canonical_model_id(mid): (mid, pid) for mid, pid in active_db_models}
                for raw_mid, f_order in mfm_rows:
                    raw_canon = canonical_model_id(raw_mid)
                    if raw_canon in active_by_canon:
                        real_mid, real_pid = active_by_canon[raw_canon]
                        members.append((real_mid, real_pid, f_order))
        except Exception:
            pass

    if not members:
        return None

    return family_id, members


async def _get_next_best_ranked_model(
    db: aiosqlite.Connection,
    exclude_model_ids: list[str],
    exclude_family_ids: list[str],
    user_id: Optional[str] = None,
    candidate_model_ids: Optional[set[str]] = None,
    exclude_provider_ids: Optional[set[str]] = None,
) -> Optional[tuple[str, str, str]]:
    """
    Retorna (model_id, provider_id, display_name) do melhor modelo disponível
    no ranking geral, excluindo os modelos e famílias especificados.

    Tier 2: fallback para fora da família, baseado em nexuslocal_score.
    Garante que tanto o modelo (m.enabled = 1) quanto o provedor (p.enabled = 1) estejam ativos
    e que o provedor possua credenciais utilizáveis.
    Evita selecionar candidatos cross-provider do mesmo modelo base falho se houver outro disponível.
    """
    # Constrói lista de exclusão por família (model_ids dos membros das famílias excluídas)
    family_excluded_model_ids: list[str] = []
    for fid in exclude_family_ids:
        async with db.execute(
            "SELECT model_id FROM model_family_members WHERE family_id = ?", (fid,)
        ) as cur:
            rows = await cur.fetchall()
        family_excluded_model_ids.extend(r[0] for r in rows)

    all_excluded = set(exclude_model_ids) | set(family_excluded_model_ids)
    excluded_canonicals = {canonical_model_id(m) for m in all_excluded if m}

    key_clause, _, join_keys = _usable_key_clause(user_id)
    owner_clause = "(p.owner_user_id IS NULL OR p.owner_user_id = ?)" if user_id else "p.owner_user_id IS NULL"
    owner_params = [user_id] if user_id else []
    query_params = [user_id, user_id] + ([user_id] if user_id else []) + owner_params

    # Query: modelos e provedores habilitados com registro de ranking, não esgotados, não excluídos
    try:
        async with db.execute(
            f"""
            SELECT m.id, m.provider_id, m.display_name, r.nexuslocal_score
            FROM models m
            JOIN providers p ON p.id = m.provider_id
            JOIN model_rankings r ON r.model_id = m.id
            LEFT JOIN model_quota_status q ON q.model_id = m.id
            LEFT JOIN user_provider_settings ups ON ups.provider_id = p.id AND ups.user_id = ?
            LEFT JOIN user_model_settings ums ON ums.model_id = m.id AND ums.user_id = ?
            {join_keys}
            WHERE COALESCE(ums.enabled, m.enabled) = 1
              AND COALESCE(ups.enabled, p.enabled) = 1
              AND (q.status IS NULL OR q.status = 'available')
              AND {owner_clause}
              AND {key_clause}
            ORDER BY r.nexuslocal_score DESC
            """,
            tuple(query_params),
        ) as cur:
            rows = await cur.fetchall()
    except Exception as err:
        try:
            async with db.execute(
                f"""
                SELECT m.id, m.provider_id, m.display_name, r.nexuslocal_score
                FROM models m
                JOIN providers p ON p.id = m.provider_id
                JOIN model_rankings r ON r.model_id = m.id
                LEFT JOIN model_quota_status q ON q.model_id = m.id
                {join_keys}
                WHERE m.enabled = 1
                  AND p.enabled = 1
                  AND (q.status IS NULL OR q.status = 'available')
                  AND {key_clause}
                ORDER BY r.nexuslocal_score DESC
                """,
                tuple([user_id] if user_id else []),
            ) as cur:
                rows = await cur.fetchall()
        except Exception:
            logger.warning("Falha ao consultar model_rankings para Tier 2: %s", err)
            rows = []

    from backend.ranking.eligibility import check_candidate_eligibility
    candidate_fallback = None
    same_canonical_fallback = None

    for row in rows:
        mid, pid, dname, _ = row
        if candidate_model_ids is not None and mid not in candidate_model_ids:
            continue
        if exclude_provider_ids and pid in exclude_provider_ids:
            continue
        # Gate duro de elegibilidade (filtra breaker OPEN, quarentenas, cooldowns canônicos, saturação de quota)
        elig = await check_candidate_eligibility(
            model_id=mid,
            provider_id=pid,
            db=db,
            user_id=user_id,
            excluded_model_ids=all_excluded,
            excluded_canonicals=excluded_canonicals,
            allow_same_canonical_last_resort=False,
        )
        if not elig:
            if elig.reason == "same_canonical_already_failed" and same_canonical_fallback is None:
                elig_last = await check_candidate_eligibility(
                    model_id=mid,
                    provider_id=pid,
                    db=db,
                    user_id=user_id,
                    excluded_model_ids=all_excluded,
                    excluded_canonicals=None,
                    allow_same_canonical_last_resort=True,
                )
                if elig_last:
                    same_canonical_fallback = (mid, pid, dname)
            continue

        return mid, pid, dname

    return candidate_fallback or same_canonical_fallback


async def resolve_model_with_failover(
    requested_model_id: str,
    db: aiosqlite.Connection,
    failover_reason: str = "rate_limit",
    failover_enabled: bool = True,
    force_skip: bool = False,
    exclude_model_ids: Optional[list[str]] = None,
    user_id: Optional[str] = None,
    requirements: FallbackRequirements | None = None,
    exclude_provider_ids: Optional[set[str]] = None,
) -> ResolvedModel:
    """
    Resolve o modelo final a ser usado, com cascata de failover de 2 tiers.

    Args:
        requested_model_id: O modelo que o usuário/sistema solicitou.
        db: Conexão aberta com nexuslocal.db.
        failover_reason: Motivo do failover, se ocorrer ('rate_limit' | 'error').
        failover_enabled: Se False, não faz failover e levanta NoAvailableModelError
                          imediatamente se o modelo estiver esgotado.
        force_skip: Se True, ignora o status "available" do modelo e força o failover.
        exclude_model_ids: Lista de modelos já tentados ou throttled no mesmo turno.

    Returns:
        ResolvedModel com o modelo final (com ou sem failover).

    Raises:
        NoAvailableModelError: Se nenhum modelo disponível for encontrado.
    """
    if exclude_model_ids and requested_model_id in exclude_model_ids:
        force_skip = True

    # ── Verificação de integridade e ativação (modelo E provedor) ────────────
    key_clause, _, join_keys = _usable_key_clause(user_id)
    check_query = f"""
        SELECT COALESCE(ums.enabled, m.enabled), COALESCE(ups.enabled, p.enabled), m.provider_id, m.display_name,
               CASE WHEN {key_clause} THEN 1 ELSE 0 END AS has_usable_key
        FROM models m
        JOIN providers p ON p.id = m.provider_id
        LEFT JOIN user_provider_settings ups ON ups.provider_id = p.id AND ups.user_id = ?
        LEFT JOIN user_model_settings ums ON ums.model_id = m.id AND ums.user_id = ?
        {join_keys}
        WHERE m.id = ?
          AND (p.owner_user_id IS NULL OR p.owner_user_id = ?)
    """
    check_params = [user_id, user_id] + ([user_id] if user_id else []) + [requested_model_id, user_id or ""]
    try:
        async with db.execute(check_query, tuple(check_params)) as cur:
            model_row = await cur.fetchone()
    except Exception:
        # Fallback se user_provider_settings não existir (ex: schemas de teste em memória)
        check_query_fallback = f"""
            SELECT m.enabled, p.enabled, m.provider_id, m.display_name,
                   CASE WHEN {key_clause} THEN 1 ELSE 0 END AS has_usable_key
            FROM models m
            JOIN providers p ON p.id = m.provider_id
            {join_keys}
            WHERE m.id = ?
        """
        async with db.execute(check_query_fallback, tuple(([user_id] if user_id else []) + [requested_model_id])) as cur:
            model_row = await cur.fetchone()

    provider_id = None
    display_name = None
    skip_reason = failover_reason

    if not model_row:
        if not failover_enabled:
            raise NoAvailableModelError(
                f"Modelo '{requested_model_id}' não encontrado no banco de dados."
            )
        force_skip = True
        skip_reason = "model_not_found"
    else:
        m_enabled, p_enabled, provider_id, display_name, has_usable_key = model_row
        if not m_enabled or not p_enabled or not has_usable_key:
            force_skip = True
            if not p_enabled:
                skip_reason = "provider_disabled"
            elif not m_enabled:
                skip_reason = "model_disabled"
            else:
                skip_reason = "missing_key"
            failover_reason = skip_reason

    if exclude_provider_ids and provider_id in exclude_provider_ids:
        force_skip = True
        skip_reason = "provider_reserved_in_turn"
        failover_reason = skip_reason

    # ── Verificação do modelo solicitado via Gate de Elegibilidade ───────────
    from backend.ranking.eligibility import check_candidate_eligibility
    requested_eligibility = await check_candidate_eligibility(
        model_id=requested_model_id,
        provider_id=provider_id or "",
        db=db,
        user_id=user_id,
        excluded_model_ids=set(exclude_model_ids or []),
        excluded_canonicals=None,
    )

    if requested_eligibility and not force_skip:
        # Verifica cota preemptiva ANTES de tentar a chamada real
        from backend.ranking.quota_tracker import get_quota_health, QuotaHealth
        health = await get_quota_health(requested_model_id, db)
        
        if health == QuotaHealth.NEAR_LIMIT:
            logger.warning(
                f"Modelo '{requested_model_id}' está NEAR_LIMIT (cota preemptiva quase esgotada). "
                f"Forçando desvio preventivo..."
            )
            return await resolve_model_with_failover(
                requested_model_id, 
                db, 
                failover_reason="preemptive_quota", 
                failover_enabled=failover_enabled, 
                force_skip=True,
                exclude_model_ids=exclude_model_ids,
                user_id=user_id,
                requirements=requirements,
                exclude_provider_ids=exclude_provider_ids,
            )

        # Caminho feliz — sem failover
        return ResolvedModel(
            model_id=requested_model_id,
            provider_id=provider_id,
            display_name=display_name,
            was_failover=False,
            original_model_id=requested_model_id,
        )

    # Modelo esgotado ou desabilitado — verificar se failover está habilitado
    if not failover_enabled:
        status_label = requested_eligibility.reason if not requested_eligibility else (skip_reason if force_skip else "unavailable")
        raise NoAvailableModelError(
            f"Modelo '{requested_model_id}' está indisponível ({status_label}) e failover automático está desabilitado."
        )

    status_label = requested_eligibility.reason if not requested_eligibility else (skip_reason if force_skip else "unavailable")
    if status_label == "already_attempted_in_cascade":
        logger.debug(
            f"Modelo '{requested_model_id}' já tentado nesta cascata ({status_label}). "
            f"Continuando cascata de failover..."
        )
    else:
        logger.warning(
            f"Modelo '{requested_model_id}' está {status_label}. "
            f"Iniciando cascata de failover..."
        )

    pools = await _fallback_model_pools(db, requirements) if requirements else (None,)
    family_result = await _get_family_for_model(requested_model_id, db, user_id=user_id)
    for pool in pools:
        if pool is not None and not pool:
            continue
        fallback = await _resolve_fallback_in_pool(
            requested_model_id, db, failover_reason, exclude_model_ids,
            user_id, family_result, pool,
            exclude_provider_ids=exclude_provider_ids,
        )
        if fallback:
            return fallback

    raise NoAvailableModelError(
        f"Todos os modelos configurados estão indisponíveis. "
        f"Não foi possível realizar failover a partir de '{requested_model_id}'."
    )


async def _resolve_fallback_in_pool(
    requested_model_id: str, db: aiosqlite.Connection, failover_reason: str,
    exclude_model_ids: list[str] | None, user_id: str | None,
    family_result: tuple[str, list[tuple[str, str, int]]] | None,
    candidate_model_ids: set[str] | None,
    exclude_provider_ids: Optional[set[str]] = None,
) -> ResolvedModel | None:
    from backend.ranking.eligibility import check_candidate_eligibility

    excluded_canonicals = {canonical_model_id(m) for m in (exclude_model_ids or []) if m}
    if requested_model_id:
        excluded_canonicals.add(canonical_model_id(requested_model_id))

    # ── Tier 1 — Irmãos da mesma família ─────────────────────────────────────
    family_id: Optional[str] = None
    candidate_same_canonical = None

    if family_result:
        family_id, members = family_result
        logger.info(
            f"Tier 1: família '{family_id}' com {len(members)} membros. "
            f"Tentando irmãos em ordem de fallback..."
        )

        for member_model_id, member_provider_id, fallback_order in members:
            if candidate_model_ids is not None and member_model_id not in candidate_model_ids:
                continue
            if exclude_provider_ids and member_provider_id in exclude_provider_ids:
                continue
            # Pula o modelo original ou modelos já excluídos
            if member_model_id == requested_model_id or (exclude_model_ids and member_model_id in exclude_model_ids):
                continue

            member_elig = await check_candidate_eligibility(
                model_id=member_model_id,
                provider_id=member_provider_id,
                db=db,
                user_id=user_id,
                excluded_model_ids=set(exclude_model_ids or []),
                excluded_canonicals=excluded_canonicals,
                allow_same_canonical_last_resort=False,
            )
            if not member_elig:
                if member_elig.reason == "same_canonical_already_failed" and candidate_same_canonical is None:
                    member_elig_last = await check_candidate_eligibility(
                        model_id=member_model_id,
                        provider_id=member_provider_id,
                        db=db,
                        user_id=user_id,
                        excluded_model_ids=set(exclude_model_ids or []),
                        excluded_canonicals=None,
                        allow_same_canonical_last_resort=True,
                    )
                    if member_elig_last:
                        dname = await _get_display_name(member_model_id, db)
                        candidate_same_canonical = ResolvedModel(
                            model_id=member_model_id,
                            provider_id=member_provider_id,
                            display_name=dname,
                            was_failover=True,
                            original_model_id=requested_model_id,
                            failover_reason=failover_reason,
                            family_id=family_id,
                        )
                continue

            display_name = await _get_display_name(member_model_id, db)
            logger.info(
                f"✅ Tier 1 failover: '{requested_model_id}' → '{member_model_id}' "
                f"(fallback_order={fallback_order})"
            )
            return ResolvedModel(
                model_id=member_model_id,
                provider_id=member_provider_id,
                display_name=display_name,
                was_failover=True,
                original_model_id=requested_model_id,
                failover_reason=failover_reason,
                family_id=family_id,
            )

        logger.warning(
            f"Tier 1 esgotado: todos os membros da família '{family_id}' indisponíveis. "
            f"Avançando para Tier 2..."
        )
    else:
        logger.info(
            f"Modelo '{requested_model_id}' não pertence a nenhuma família. "
            f"Indo direto para Tier 2 (ranking geral)..."
        )

    # ── Tier 2 — Melhor modelo disponível no ranking geral ───────────────────
    all_excluded = list(set([requested_model_id] + (exclude_model_ids or [])))
    next_best = await _get_next_best_ranked_model(
        db=db,
        exclude_model_ids=all_excluded,
        exclude_family_ids=[family_id] if family_id else [],
        user_id=user_id,
        candidate_model_ids=candidate_model_ids,
        exclude_provider_ids=exclude_provider_ids,
    )

    if next_best:
        nb_model_id, nb_provider_id, nb_display_name = next_best
        logger.info(
            f"✅ Tier 2 failover: '{requested_model_id}' → '{nb_model_id}' "
            f"(melhor score disponível no ranking geral)"
        )
        return ResolvedModel(
            model_id=nb_model_id,
            provider_id=nb_provider_id,
            display_name=nb_display_name,
            was_failover=True,
            original_model_id=requested_model_id,
            failover_reason=failover_reason,
            family_id=None,
        )

    if candidate_same_canonical:
        logger.info(
            f"✅ Failover (último recurso cross-provider): '{requested_model_id}' → '{candidate_same_canonical.model_id}'"
        )
        return candidate_same_canonical

    return None
