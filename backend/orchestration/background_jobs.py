"""Fila durável de pós-processamento Always-On (P0.1).

Gerencia trabalhos em segundo plano persistidos em SQLite (`background_jobs`):
  - `project_turn_index`: indexação de turno Q+A de Projetos + síntese coalescida
  - `memory_extract`: extração pessoal de fatos duráveis encerrada no turno alvo

Garantias:
  - Apenas referências técnicas, estado, tentativas e próximo horário na tabela/logs
    (jamais texto de conversa, prompts, memórias ou credenciais).
  - Claim atômico com prazo de posse (`lease_owner` + `lease_expires_at`) e
    finalização condicionada à posse vigente.
  - Conexões curtas de SQLite (nunca mantém transação durante embeddings ou LLM).
  - Preferência pelo chat (cede prioridade quando há turno ativo ou 429/cooldown).
  - Revalidação de dono, vínculo de projeto, mensagens e `memory_enabled`/`memory_epoch`
    antes de processar e antes de gravar.
"""

from __future__ import annotations

import asyncio
import os
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Optional

import aiosqlite

from backend.database import DB_PATH
from backend.logging_config import get_logger

logger = get_logger(__name__)

DEFAULT_LEASE_SECONDS = 90
DEFAULT_MAX_ATTEMPTS = 5
MAX_CONCURRENCY = 2
SWEEP_INTERVAL_SECONDS = 15.0

_worker_task: Optional[asyncio.Task] = None
_worker_stop_event: Optional[asyncio.Event] = None
_worker_wake_event: Optional[asyncio.Event] = None
_worker_paused: bool = False
_active_chat_probe: Optional[Callable[[], bool]] = None
_project_synth_locks: dict[str, asyncio.Lock] = {}


def set_active_chat_probe(probe: Optional[Callable[[], bool]]) -> None:
    """Registra callback que indica se há turnos de chat em andamento no momento."""
    global _active_chat_probe
    _active_chat_probe = probe


def has_active_chat_turns() -> bool:
    if _active_chat_probe is None:
        return False
    try:
        return bool(_active_chat_probe())
    except Exception:
        return False


def pause_worker() -> None:
    global _worker_paused
    _worker_paused = True


def resume_worker() -> None:
    global _worker_paused
    _worker_paused = False
    wake_worker()


def is_worker_paused() -> bool:
    return _worker_paused


def wake_worker() -> None:
    """Acorda imediatamente o loop consumidor se estiver dormindo."""
    if _worker_wake_event is not None:
        _worker_wake_event.set()


def _get_project_synth_lock(project_id: str) -> asyncio.Lock:
    lock = _project_synth_locks.get(project_id)
    if lock is None:
        lock = asyncio.Lock()
        _project_synth_locks[project_id] = lock
    return lock


async def is_background_jobs_enabled(
    db: Optional[aiosqlite.Connection] = None,
    *,
    db_path: str | Path | None = None,
) -> bool:
    """Kill-switch operacional: env ALWAYS_ON_BG_JOBS_ENABLED > meta.always_on_bg_jobs_enabled > True."""
    env_val = os.getenv("ALWAYS_ON_BG_JOBS_ENABLED")
    if env_val is not None:
        return env_val.strip().lower() not in ("0", "false", "no", "off")
    owns = db is None
    conn = await aiosqlite.connect(str(db_path or DB_PATH), timeout=5.0) if owns else db
    try:
        async with conn.execute(
            "SELECT value FROM meta WHERE key = 'always_on_bg_jobs_enabled'"
        ) as cur:
            row = await cur.fetchone()
        if row and row[0] is not None:
            return str(row[0]).strip().lower() not in ("0", "false", "no", "off")
    except Exception:
        pass
    finally:
        if owns and conn is not None:
            await conn.close()
    return True


async def enqueue_background_job(
    db: aiosqlite.Connection,
    *,
    job_type: str,
    user_id: str,
    conversation_id: Optional[str] = None,
    project_id: Optional[str] = None,
    user_message_id: Optional[str] = None,
    assistant_message_id: Optional[str] = None,
    request_id: Optional[str] = None,
    model_id: Optional[str] = None,
    provider_id: Optional[str] = None,
    dedup_key: Optional[str] = None,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    memory_epoch: Optional[int] = None,
    commit: bool = True,
) -> Optional[str]:
    """Enfileira trabalho durável dentro da conexão/transação fornecida."""
    if not job_type or not user_id:
        return None
    if dedup_key is None and conversation_id:
        anchor = assistant_message_id or user_message_id or request_id or "conv"
        dedup_key = f"{job_type}:{conversation_id}:{anchor}"

    if memory_epoch is None and job_type == "memory_extract":
        try:
            async with db.execute(
                "SELECT COALESCE(memory_epoch, 0) FROM user_profiles WHERE user_id = ?",
                (user_id,),
            ) as cur:
                erow = await cur.fetchone()
            memory_epoch = int(erow[0] or 0) if erow else 0
        except (sqlite3.OperationalError, aiosqlite.OperationalError):
            memory_epoch = 0

    job_id = f"bg_{uuid.uuid4().hex}"
    try:
        cur = await db.execute(
            """INSERT INTO background_jobs (
                   id, job_type, user_id, conversation_id, project_id,
                   user_message_id, assistant_message_id, request_id,
                   model_id, provider_id, dedup_key, status,
                   attempts, max_attempts, memory_epoch,
                   next_eligible_at, created_at, updated_at
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', 0, ?, ?, datetime('now'), datetime('now'), datetime('now'))
               ON CONFLICT DO NOTHING""",
            (
                job_id,
                job_type,
                user_id,
                conversation_id,
                project_id,
                user_message_id,
                assistant_message_id,
                request_id,
                model_id,
                provider_id,
                dedup_key,
                int(max_attempts),
                int(memory_epoch or 0),
            ),
        )
        if commit:
            await db.commit()
        return job_id if (cur.rowcount or 0) > 0 else None
    except (sqlite3.OperationalError, aiosqlite.OperationalError) as exc:
        logger.debug("[bg_jobs] enqueue skipped (%s)", type(exc).__name__)
        return None


async def invalidate_jobs(
    db: Optional[aiosqlite.Connection] = None,
    *,
    conversation_id: Optional[str] = None,
    project_id: Optional[str] = None,
    user_id: Optional[str] = None,
    job_type: Optional[str] = None,
    reason_code: str = "invalidated",
    commit: bool = True,
) -> int:
    """Invalida trabalhos pendentes ou em execução correspondentes aos filtros."""
    clauses = ["status IN ('pending', 'running')", "invalidated_at IS NULL"]
    params: list[Any] = [reason_code]
    if conversation_id:
        clauses.append("conversation_id = ?")
        params.append(conversation_id)
    if project_id:
        clauses.append("project_id = ?")
        params.append(project_id)
    if user_id:
        clauses.append("user_id = ?")
        params.append(user_id)
    if job_type:
        clauses.append("job_type = ?")
        params.append(job_type)
    if len(params) == 1:
        return 0

    owns = db is None
    conn = await aiosqlite.connect(DB_PATH, timeout=5.0) if owns else db
    try:
        try:
            cur = await conn.execute(
                f"""UPDATE background_jobs
                    SET status = 'cancelled',
                        invalidated_at = datetime('now'),
                        last_error_code = ?,
                        updated_at = datetime('now')
                    WHERE {' AND '.join(clauses)}""",
                params,
            )
            if commit:
                await conn.commit()
            return int(cur.rowcount or 0)
        except (sqlite3.OperationalError, aiosqlite.OperationalError):
            return 0
    finally:
        if owns and conn is not None:
            await conn.close()


async def recover_background_jobs_on_startup(db_path: str | Path | None = None) -> int:
    """Reabilita trabalhos deixados em 'running' por reinício abrupto do processo."""
    resolved = str(db_path or DB_PATH)
    try:
        async with aiosqlite.connect(resolved, timeout=10.0) as db:
            cur = await db.execute(
                """UPDATE background_jobs
                   SET status = 'pending',
                       lease_owner = NULL,
                       lease_expires_at = NULL,
                       last_error_code = COALESCE(last_error_code, 'recovered_on_restart'),
                       updated_at = datetime('now')
                   WHERE status = 'running' AND invalidated_at IS NULL"""
            )
            await db.commit()
            count = int(cur.rowcount or 0)
            if count:
                logger.warning("[bg_jobs] %d job(s) órfão(s) reabilitado(s) no startup", count)
            return count
    except (sqlite3.OperationalError, aiosqlite.OperationalError):
        return 0


async def claim_next_job(
    *,
    db_path: str | Path | None = None,
    lease_owner: str,
    lease_seconds: int = DEFAULT_LEASE_SECONDS,
    prefer_non_llm: bool = False,
) -> Optional[dict[str, Any]]:
    """Claim atômico do próximo trabalho elegível (ou com lease expirado)."""
    resolved = str(db_path or DB_PATH)
    order_expr = (
        "CASE WHEN job_type = 'project_turn_index' THEN 0 ELSE 1 END, next_eligible_at ASC, created_at ASC"
        if prefer_non_llm
        else "CASE WHEN job_type = 'project_turn_index' THEN 0 ELSE 1 END, created_at ASC"
    )
    async with aiosqlite.connect(resolved, timeout=10.0) as db:
        db.row_factory = aiosqlite.Row
        try:
            async with db.execute(
                f"""SELECT id FROM background_jobs
                    WHERE invalidated_at IS NULL
                      AND (
                            (status = 'pending' AND datetime(next_eligible_at) <= datetime('now'))
                         OR (status = 'running' AND lease_expires_at IS NOT NULL AND datetime(lease_expires_at) <= datetime('now'))
                      )
                    ORDER BY {order_expr}
                    LIMIT 5"""
            ) as cur:
                candidates = [r["id"] for r in await cur.fetchall()]
        except (sqlite3.OperationalError, aiosqlite.OperationalError):
            return None

        for cid in candidates:
            cur = await db.execute(
                """UPDATE background_jobs
                   SET status = 'running',
                       lease_owner = ?,
                       lease_expires_at = datetime('now', ?),
                       attempts = attempts + 1,
                       updated_at = datetime('now')
                   WHERE id = ?
                     AND invalidated_at IS NULL
                     AND (
                           (status = 'pending' AND datetime(next_eligible_at) <= datetime('now'))
                        OR (status = 'running' AND lease_expires_at IS NOT NULL AND datetime(lease_expires_at) <= datetime('now'))
                     )""",
                (lease_owner, f"+{int(lease_seconds)} seconds", cid),
            )
            if (cur.rowcount or 0) == 1:
                await db.commit()
                async with db.execute("SELECT * FROM background_jobs WHERE id = ?", (cid,)) as jcur:
                    row = await jcur.fetchone()
                return dict(row) if row else None
        await db.rollback()
        return None


async def _complete_job(db_path: str, job_id: str, lease_owner: str) -> bool:
    async with aiosqlite.connect(db_path, timeout=10.0) as db:
        cur = await db.execute(
            """UPDATE background_jobs
               SET status = 'completed',
                   lease_owner = NULL,
                   lease_expires_at = NULL,
                   completed_at = datetime('now'),
                   updated_at = datetime('now')
               WHERE id = ? AND lease_owner = ? AND status = 'running' AND invalidated_at IS NULL""",
            (job_id, lease_owner),
        )
        await db.commit()
        return (cur.rowcount or 0) == 1


async def _cancel_job(db_path: str, job_id: str, lease_owner: str, reason_code: str) -> bool:
    async with aiosqlite.connect(db_path, timeout=10.0) as db:
        cur = await db.execute(
            """UPDATE background_jobs
               SET status = 'cancelled',
                   lease_owner = NULL,
                   lease_expires_at = NULL,
                   last_error_code = ?,
                   invalidated_at = COALESCE(invalidated_at, datetime('now')),
                   updated_at = datetime('now')
               WHERE id = ? AND lease_owner = ? AND status = 'running'""",
            (reason_code[:80], job_id, lease_owner),
        )
        await db.commit()
        return (cur.rowcount or 0) == 1


async def _fail_or_reschedule_job(
    db_path: str,
    job_id: str,
    lease_owner: str,
    *,
    attempts: int,
    max_attempts: int,
    error_code: str,
    terminal: bool = False,
    retry_after_s: Optional[float] = None,
) -> str:
    if terminal or attempts >= max_attempts:
        async with aiosqlite.connect(db_path, timeout=10.0) as db:
            await db.execute(
                """UPDATE background_jobs
                   SET status = 'failed',
                       lease_owner = NULL,
                       lease_expires_at = NULL,
                       last_error_code = ?,
                       updated_at = datetime('now')
                   WHERE id = ? AND lease_owner = ? AND status = 'running'""",
                (error_code[:80], job_id, lease_owner),
            )
            await db.commit()
        return "failed"

    delay_s = int(max(3, min(600, retry_after_s if retry_after_s is not None else (5 * (2 ** max(0, attempts - 1))))))
    async with aiosqlite.connect(db_path, timeout=10.0) as db:
        await db.execute(
            """UPDATE background_jobs
               SET status = 'pending',
                   lease_owner = NULL,
                   lease_expires_at = NULL,
                   last_error_code = ?,
                   next_eligible_at = datetime('now', ?),
                   updated_at = datetime('now')
               WHERE id = ? AND lease_owner = ? AND status = 'running' AND invalidated_at IS NULL""",
            (error_code[:80], f"+{delay_s} seconds", job_id, lease_owner),
        )
        await db.commit()
    return "rescheduled"


async def _defer_without_attempt(
    db_path: str,
    job_id: str,
    lease_owner: str,
    *,
    delay_seconds: int,
    reason_code: str,
) -> None:
    async with aiosqlite.connect(db_path, timeout=10.0) as db:
        await db.execute(
            """UPDATE background_jobs
               SET status = 'pending',
                   attempts = MAX(0, attempts - 1),
                   lease_owner = NULL,
                   lease_expires_at = NULL,
                   last_error_code = ?,
                   next_eligible_at = datetime('now', ?),
                   updated_at = datetime('now')
               WHERE id = ? AND lease_owner = ? AND status = 'running' AND invalidated_at IS NULL""",
            (reason_code[:80], f"+{max(1, int(delay_seconds))} seconds", job_id, lease_owner),
        )
        await db.commit()


async def _is_lease_still_valid(db_path: str, job_id: str, lease_owner: str) -> bool:
    async with aiosqlite.connect(db_path, timeout=5.0) as db:
        async with db.execute(
            "SELECT status, lease_owner, invalidated_at FROM background_jobs WHERE id = ?",
            (job_id,),
        ) as cur:
            row = await cur.fetchone()
    return bool(row and row[0] == "running" and row[1] == lease_owner and row[2] is None)


async def _execute_project_turn_index(job: dict[str, Any], db_path: str) -> str:
    """Indexa turno de projeto e dispara síntese coalescida preservando anotações manuais."""
    job_id = job["id"]
    lease_owner = job["lease_owner"]
    user_id = job["user_id"]
    conv_id = job.get("conversation_id")
    project_id = job.get("project_id")
    u_msg_id = job.get("user_message_id")
    a_msg_id = job.get("assistant_message_id")

    if not conv_id or not project_id or not u_msg_id or not a_msg_id:
        await _cancel_job(db_path, job_id, lease_owner, "missing_references")
        return "cancelled"

    # 1. Validação curta em DB (sem manter transação durante embeddings)
    u_text = ""
    a_text = ""
    async with aiosqlite.connect(db_path, timeout=10.0) as db:
        if not await _is_lease_still_valid(db_path, job_id, lease_owner):
            return "cancelled"
        async with db.execute(
            """SELECT c.user_id, c.project_id, p.archived
               FROM conversations c
               JOIN projects p ON p.id = c.project_id
               WHERE c.id = ?""",
            (conv_id,),
        ) as cur:
            crow = await cur.fetchone()
        if not crow or crow[0] != user_id or crow[1] != project_id or int(crow[2] or 0) != 0:
            await _cancel_job(db_path, job_id, lease_owner, "scope_or_owner_invalid")
            return "cancelled"

        try:
            async with db.execute(
                """SELECT id, content, COALESCE(memory_eligible, 1), COALESCE(kind, '')
                   FROM messages WHERE conversation_id = ? AND id IN (?, ?)""",
                (conv_id, u_msg_id, a_msg_id),
            ) as mcur:
                mrows = {
                    r[0]: ((r[1] or ""), 1 if r[2] is None else int(r[2]), str(r[3] or ""))
                    for r in await mcur.fetchall()
                }
        except Exception:
            async with db.execute(
                "SELECT id, content FROM messages WHERE conversation_id = ? AND id IN (?, ?)",
                (conv_id, u_msg_id, a_msg_id),
            ) as mcur:
                mrows = {
                    r[0]: ((r[1] or ""), 1, "")
                    for r in await mcur.fetchall()
                }
        if u_msg_id not in mrows or a_msg_id not in mrows:
            await _cancel_job(db_path, job_id, lease_owner, "messages_deleted")
            return "cancelled"
        u_text = mrows[u_msg_id][0]
        a_text = mrows[a_msg_id][0]
        # Etapa 03: turno sem memória pessoal não vira contexto aprendido do
        # projeto. Remove chunks derivados já criados para este par; fatos e
        # instruções do projeto já salvos não são apagados.
        turn_blocked = any(
            (1 if eligible is None else int(eligible)) == 0 or kind == "proactive"
            for _text, eligible, kind in (mrows[u_msg_id], mrows[a_msg_id])
        )
        if turn_blocked:
            await db.execute(
                "DELETE FROM chat_chunks WHERE chat_session_id = ? AND user_message_id = ? AND project_id = ?",
                (conv_id, u_msg_id, project_id),
            )
            await db.commit()
            await _complete_job(db_path, job_id, lease_owner)
            return "completed"

    if not a_text.strip():
        await _complete_job(db_path, job_id, lease_owner)
        return "completed"

    # 2. Indexação vetorial/chunking fora da transação SQLite
    from backend.projects.indexer import index_chat_turn
    from backend.projects.memory_job import (
        maybe_synthesize_project_memory,
        refresh_project_task_progress,
    )

    try:
        await index_chat_turn(
            conv_id,
            project_id,
            u_text,
            a_text,
            user_message_id=u_msg_id,
            assistant_message_id=a_msg_id,
        )
    except Exception as idx_err:
        return await _fail_or_reschedule_job(
            db_path,
            job_id,
            lease_owner,
            attempts=int(job["attempts"]),
            max_attempts=int(job["max_attempts"]),
            error_code=f"index_{type(idx_err).__name__.lower()}",
        )

    # 3. Revalida posse e vínculo vigentes ANTES de confirmar ou sintetizar
    async with aiosqlite.connect(db_path, timeout=10.0) as db:
        still_valid_lease = await _is_lease_still_valid(db_path, job_id, lease_owner)
        async with db.execute(
            """SELECT c.user_id, c.project_id
               FROM conversations c
               JOIN projects p ON p.id = c.project_id
               WHERE c.id = ? AND p.archived = 0""",
            (conv_id,),
        ) as cur:
            crow2 = await cur.fetchone()
        scope_ok = bool(crow2 and crow2[0] == user_id and crow2[1] == project_id)
        if not still_valid_lease or not scope_ok:
            await db.execute(
                "DELETE FROM chat_chunks WHERE chat_session_id = ? AND user_message_id = ? AND project_id = ?",
                (conv_id, u_msg_id, project_id),
            )
            await db.commit()
            await _cancel_job(db_path, job_id, lease_owner, "scope_changed_during_index")
            return "cancelled"

        # Verifica se há mais indexações pendentes para o mesmo projeto (coalescência)
        async with db.execute(
            """SELECT COUNT(*) FROM background_jobs
               WHERE project_id = ? AND job_type = 'project_turn_index'
                 AND status IN ('pending', 'running') AND id != ? AND invalidated_at IS NULL""",
            (project_id, job_id),
        ) as pcur:
            more_pending = int((await pcur.fetchone())[0] or 0)

    committed = await _complete_job(db_path, job_id, lease_owner)
    if not committed:
        return "lost_lease"

    try:
        await refresh_project_task_progress(
            project_id,
            conversation_id=conv_id,
            db_path=db_path,
        )
    except Exception as prog_err:
        logger.warning(
            "[bg_jobs] atualização de progresso de tarefa falhou project=%s err=%s",
            project_id,
            type(prog_err).__name__,
        )

    if more_pending == 0:
        async with _get_project_synth_lock(project_id):
            try:
                await maybe_synthesize_project_memory(project_id)
            except Exception as synth_err:
                logger.warning(
                    "[bg_jobs] síntese de projeto falhou project=%s err=%s",
                    project_id,
                    type(synth_err).__name__,
                )
    return "completed"


async def _execute_memory_extract(job: dict[str, Any], db_path: str) -> str:
    """Executa extração pessoal de memória com respeito a prioridade do chat e revalidação."""
    job_id = job["id"]
    lease_owner = job["lease_owner"]
    user_id = job["user_id"]
    conv_id = job.get("conversation_id")
    model_id = job.get("model_id") or ""
    provider_id = job.get("provider_id") or ""
    target_msg_id = job.get("assistant_message_id") or job.get("user_message_id")
    expected_epoch = job.get("memory_epoch")
    expected_project_id = job.get("project_id")

    if not conv_id:
        await _cancel_job(db_path, job_id, lease_owner, "missing_conversation_id")
        return "cancelled"

    # Preferência pelo chat: cede prioridade quando há turno ativo ou provedor throttled
    if has_active_chat_turns():
        await _defer_without_attempt(
            db_path, job_id, lease_owner, delay_seconds=4, reason_code="yield_active_chat"
        )
        return "deferred"

    if provider_id:
        try:
            from backend.ranking.token_bucket import token_bucket_manager
            if not token_bucket_manager.is_provider_available(provider_id):
                await _defer_without_attempt(
                    db_path, job_id, lease_owner, delay_seconds=10, reason_code="yield_provider_bucket"
                )
                return "deferred"
        except Exception:
            pass

    from backend.memory import run_memory_extraction_for_turn

    outcome = await run_memory_extraction_for_turn(
        user_id=user_id,
        conversation_id=conv_id,
        model_id=model_id,
        provider_id=provider_id,
        target_message_id=target_msg_id,
        expected_memory_epoch=expected_epoch,
        expected_project_id=expected_project_id,
        validate_job_lease=(job_id, lease_owner),
    )

    if outcome.status in ("ok", "empty_ok"):
        ok = await _complete_job(db_path, job_id, lease_owner)
        return "completed" if ok else "lost_lease"
    if outcome.status == "disabled":
        await _cancel_job(db_path, job_id, lease_owner, outcome.error_code or "disabled")
        return "cancelled"
    if outcome.status == "terminal_error":
        return await _fail_or_reschedule_job(
            db_path,
            job_id,
            lease_owner,
            attempts=int(job["attempts"]),
            max_attempts=int(job["max_attempts"]),
            error_code=outcome.error_code or "terminal_error",
            terminal=True,
        )
    return await _fail_or_reschedule_job(
        db_path,
        job_id,
        lease_owner,
        attempts=int(job["attempts"]),
        max_attempts=int(job["max_attempts"]),
        error_code=outcome.error_code or "transient_error",
        terminal=False,
        retry_after_s=outcome.retry_after,
    )


async def process_one_background_job(
    *,
    db_path: str | Path | None = None,
    lease_owner: Optional[str] = None,
    lease_seconds: int = DEFAULT_LEASE_SECONDS,
) -> Optional[dict[str, Any]]:
    """Processa até um trabalho elegível da fila; retorna resumo técnico ou None se vazio."""
    resolved = str(db_path or DB_PATH)
    if _worker_paused or not await is_background_jobs_enabled(db_path=resolved):
        return None

    owner = lease_owner or f"worker-{uuid.uuid4().hex[:12]}"
    job = await claim_next_job(
        db_path=resolved,
        lease_owner=owner,
        lease_seconds=lease_seconds,
        prefer_non_llm=has_active_chat_turns(),
    )
    if not job:
        return None

    t0 = time.perf_counter()
    job_type = job["job_type"]
    try:
        if job_type == "project_turn_index":
            result_status = await _execute_project_turn_index(job, resolved)
        elif job_type == "memory_extract":
            result_status = await _execute_memory_extract(job, resolved)
        else:
            await _cancel_job(resolved, job["id"], owner, f"unknown_type:{job_type}")
            result_status = "cancelled"
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        result_status = await _fail_or_reschedule_job(
            resolved,
            job["id"],
            owner,
            attempts=int(job["attempts"]),
            max_attempts=int(job["max_attempts"]),
            error_code=type(exc).__name__.lower(),
        )

    latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    logger.info(
        "[bg_jobs] id=%s type=%s conv=%s proj=%s attempt=%s status=%s latency_ms=%.1f",
        job["id"],
        job_type,
        job.get("conversation_id"),
        job.get("project_id"),
        job.get("attempts"),
        result_status,
        latency_ms,
    )
    return {
        "job_id": job["id"],
        "job_type": job_type,
        "status": result_status,
        "latency_ms": latency_ms,
        "attempts": job.get("attempts"),
    }


async def drain_background_jobs(
    *,
    db_path: str | Path | None = None,
    max_jobs: int = 50,
) -> list[dict[str, Any]]:
    """Drena trabalhos elegíveis em sequência (útil em testes e varredura inicial)."""
    results: list[dict[str, Any]] = []
    for _ in range(max_jobs):
        res = await process_one_background_job(db_path=db_path)
        if res is None:
            break
        results.append(res)
        if res["status"] == "deferred":
            break
    return results


async def get_background_jobs_stats(db_path: str | Path | None = None) -> dict[str, Any]:
    """Contagens operacionais sem texto de usuário/memória."""
    resolved = str(db_path or DB_PATH)
    out: dict[str, Any] = {
        "enabled": await is_background_jobs_enabled(),
        "paused": _worker_paused,
        "pending": 0,
        "running": 0,
        "failed": 0,
        "completed": 0,
        "oldest_pending_age_s": None,
    }
    try:
        async with aiosqlite.connect(resolved, timeout=5.0) as db:
            async with db.execute(
                "SELECT status, COUNT(*) FROM background_jobs GROUP BY status"
            ) as cur:
                for st, cnt in await cur.fetchall():
                    if st in out:
                        out[st] = int(cnt or 0)
            async with db.execute(
                """SELECT (julianday('now') - julianday(MIN(created_at))) * 86400.0
                   FROM background_jobs
                   WHERE status = 'pending' AND invalidated_at IS NULL"""
            ) as cur:
                row = await cur.fetchone()
                if row and row[0] is not None:
                    out["oldest_pending_age_s"] = round(max(0.0, float(row[0])), 2)
    except Exception:
        pass
    return out


async def _worker_loop() -> None:
    sem = asyncio.Semaphore(MAX_CONCURRENCY)
    inflight: set[asyncio.Task] = set()

    async def _run_slot() -> Optional[dict[str, Any]]:
        async with sem:
            return await process_one_background_job()

    try:
        while _worker_stop_event is not None and not _worker_stop_event.is_set():
            try:
                if not _worker_paused and await is_background_jobs_enabled():
                    while len(inflight) < MAX_CONCURRENCY:
                        # Claim check before spawning extra idle tasks
                        res = await _run_slot()
                        if res is None or res["status"] == "deferred":
                            if res and res["status"] == "deferred":
                                await asyncio.sleep(1.0)
                            break
                        # If more jobs may be waiting, run remaining slots concurrently
                        if len(inflight) < MAX_CONCURRENCY - 1:
                            t = asyncio.create_task(_run_slot())
                            inflight.add(t)
                            t.add_done_callback(inflight.discard)
                if inflight:
                    done, _ = await asyncio.wait(inflight, timeout=1.0)
                    for d in done:
                        try:
                            await d
                        except Exception:
                            pass
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("[bg_jobs] erro no loop consumidor (%s)", type(exc).__name__)

            if _worker_wake_event is None or _worker_stop_event is None:
                break
            _worker_wake_event.clear()
            try:
                await asyncio.wait_for(_worker_wake_event.wait(), timeout=SWEEP_INTERVAL_SECONDS)
            except asyncio.TimeoutError:
                continue
            except asyncio.CancelledError:
                raise
    finally:
        for t in list(inflight):
            if not t.done():
                t.cancel()
        if inflight:
            await asyncio.gather(*inflight, return_exceptions=True)


async def start_background_worker() -> None:
    """Recupera leases órfãos e inicia o consumidor interno em background."""
    global _worker_task, _worker_stop_event, _worker_wake_event
    await recover_background_jobs_on_startup()
    if _worker_task is not None and not _worker_task.done():
        wake_worker()
        return
    _worker_stop_event = asyncio.Event()
    _worker_wake_event = asyncio.Event()
    _worker_task = asyncio.create_task(_worker_loop())


async def stop_background_worker() -> None:
    """Encerra o consumidor interno graciosamente no shutdown."""
    global _worker_task, _worker_stop_event, _worker_wake_event
    if _worker_stop_event is not None:
        _worker_stop_event.set()
    if _worker_wake_event is not None:
        _worker_wake_event.set()
    if _worker_task is not None and not _worker_task.done():
        _worker_task.cancel()
        try:
            await _worker_task
        except (asyncio.CancelledError, Exception):
            pass
    _worker_task = None
