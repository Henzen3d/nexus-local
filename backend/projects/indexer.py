"""
Async indexing jobs for project files and sibling chat turns.
Supports versioned file extraction/indexing, atomic revision swaps,
resumable persisted jobs, and idempotent chat history repair.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import uuid
from pathlib import Path
from typing import Optional, Any

import aiosqlite

from backend.database import DB_PATH
from backend.projects.chunker import chunk_text, resolve_file_type
from backend.projects.embedder import embed_texts_async, embed_text_async
from backend.projects.vector_store import (
    DEFAULT_RETRIEVAL_THRESHOLD,
    DEFAULT_TOP_K,
    search_chat_chunks,
)

from backend.logging_config import get_logger

logger = get_logger(__name__)

_RAG_DEBUG = os.environ.get("PROJECTS_RAG_DEBUG", "").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
)

# Prevent concurrent double-index of the same file/version
_indexing_lock = asyncio.Lock()
_indexing_keys: set[str] = set()


async def _turn_learning_blocked(
    db: aiosqlite.Connection,
    conversation_id: str,
    user_message_id: Optional[str] = None,
    assistant_message_id: Optional[str] = None,
) -> bool:
    """True se o turno foi registrado sem memória pessoal (etapa 03).

    `messages.memory_eligible=0` (ou entrega proativa) impede o turno de virar
    contexto aprendido do projeto. Sem linhas/colunas (esquemas legados ou
    chamadas diretas sem mensagens persistidas), o comportamento antigo vale.
    """
    ids = [mid for mid in (user_message_id, assistant_message_id) if mid]
    if not ids:
        return False
    placeholders = ",".join("?" for _ in ids)
    try:
        async with db.execute(
            f"""SELECT COALESCE(memory_eligible, 1), COALESCE(kind, '')
                FROM messages
                WHERE conversation_id = ? AND id IN ({placeholders})""",
            (conversation_id, *ids),
        ) as cur:
            rows = await cur.fetchall()
    except Exception:
        return False
    return any(
        (1 if r[0] is None else int(r[0])) == 0 or str(r[1] or "") == "proactive"
        for r in rows
    )


async def _set_file_status(file_id: str, status: str, error: Optional[str] = None) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """UPDATE project_files
               SET index_status = ?, index_error = ?, indexed_at = CASE WHEN ? = 'ready'
                   THEN datetime('now') ELSE indexed_at END
               WHERE id = ?""",
            (status, error, status, file_id),
        )
        await db.commit()


async def _update_job(
    job_id: Optional[str],
    *,
    status: str,
    progress: int = 0,
    total_items: int = 0,
    error: Optional[str] = None,
    inc_attempt: bool = False,
) -> None:
    if not job_id:
        return
    try:
        async with aiosqlite.connect(DB_PATH) as db:
            if inc_attempt:
                await db.execute(
                    """UPDATE project_index_jobs
                       SET status = ?, progress = ?, total_items = ?, last_error = ?,
                           attempt_count = attempt_count + 1, updated_at = datetime('now')
                       WHERE id = ?""",
                    (status, progress, total_items, error, job_id),
                )
            else:
                await db.execute(
                    """UPDATE project_index_jobs
                       SET status = ?, progress = ?, total_items = ?, last_error = ?,
                           updated_at = datetime('now')
                       WHERE id = ?""",
                    (status, progress, total_items, error, job_id),
                )
            await db.commit()
    except Exception:
        pass


def _resolve_raw_path(raw_path: Optional[str]) -> Optional[Path]:
    if not raw_path:
        return None
    p = Path(raw_path)
    if not p.is_absolute():
        p = Path(__file__).resolve().parent.parent / raw_path
    return p if p.exists() and p.is_file() else None


async def index_project_file(
    file_id: str,
    *,
    version_id: Optional[str] = None,
    job_id: Optional[str] = None,
) -> dict:
    """
    Extract (if needed), store structured units, chunk and embed a project file version.
    Preserves previous active version if a new revision fails; swaps atomically on success.
    """
    lock_key = f"{file_id}:{version_id or 'active'}"
    async with _indexing_lock:
        if lock_key in _indexing_keys:
            return {"ok": False, "reason": "already_indexing"}
        _indexing_keys.add(lock_key)

    has_existing_active = False
    target_version_id = version_id

    try:
        async with aiosqlite.connect(DB_PATH) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                """SELECT id, project_id, filename, mime_type, raw_path, extracted_text,
                          file_hash, size_bytes, active_version_id, version_number
                   FROM project_files WHERE id = ?""",
                (file_id,),
            ) as cur:
                row = await cur.fetchone()
            if not row:
                await _update_job(job_id, status="error", error="Arquivo não encontrado.")
                return {"ok": False, "reason": "not_found"}

            project_id = row["project_id"]
            filename = row["filename"]
            mime_type = row["mime_type"] or "text/plain"
            active_vid = row["active_version_id"]
            has_existing_active = bool(active_vid and (row["extracted_text"] or "").strip() and version_id and version_id != active_vid)

            ver_row = None
            if target_version_id:
                async with db.execute(
                    "SELECT * FROM project_file_versions WHERE id = ? AND project_file_id = ?",
                    (target_version_id, file_id),
                ) as cur:
                    ver_row = await cur.fetchone()
            elif active_vid:
                target_version_id = active_vid
                async with db.execute(
                    "SELECT * FROM project_file_versions WHERE id = ?",
                    (target_version_id,),
                ) as cur:
                    ver_row = await cur.fetchone()

            if not ver_row:
                target_version_id = target_version_id or f"pfv_{uuid.uuid4().hex}"
                await db.execute(
                    """INSERT INTO project_file_versions
                       (id, project_file_id, version_number, file_hash, size_bytes, raw_path, extracted_text, status)
                       VALUES (?, ?, ?, ?, ?, ?, ?, 'pending')""",
                    (
                        target_version_id,
                        file_id,
                        row["version_number"] or 1,
                        row["file_hash"],
                        row["size_bytes"] or 0,
                        row["raw_path"],
                        row["extracted_text"],
                    ),
                )
                await db.commit()
                async with db.execute(
                    "SELECT * FROM project_file_versions WHERE id = ?",
                    (target_version_id,),
                ) as cur:
                    ver_row = await cur.fetchone()

            if not job_id:
                job_id = f"pij_{uuid.uuid4().hex}"
                await db.execute(
                    """INSERT INTO project_index_jobs
                       (id, project_id, project_file_id, version_id, job_type, status)
                       VALUES (?, ?, ?, ?, 'file_index', 'pending')""",
                    (job_id, project_id, file_id, target_version_id),
                )
                await db.commit()

        await _update_job(job_id, status="running", progress=10, total_items=100, inc_attempt=True)
        if not has_existing_active:
            await _set_file_status(file_id, "indexing")

        ver_raw_path = ver_row["raw_path"] if ver_row else row["raw_path"]
        ver_hash = ver_row["file_hash"] if ver_row else row["file_hash"]
        ver_size = (ver_row["size_bytes"] if ver_row else row["size_bytes"]) or 0
        ver_number = (ver_row["version_number"] if ver_row else row["version_number"]) or 1
        text = (ver_row["extracted_text"] if ver_row and ver_row["extracted_text"] else row["extracted_text"]) or ""
        coverage: dict[str, Any] = {}
        extractor_ver = None
        units: list[tuple[str, int, str, str, str, int]] = []  # id, idx, loc, type, content, tok

        disk_path = _resolve_raw_path(ver_raw_path)
        if disk_path is not None:
            try:
                from backend.attachments.extractors import extract_structured, EXTRACTOR_VERSION

                res = await extract_structured(
                    str(disk_path),
                    mime_type,
                    file_hash=ver_hash,
                )
                text = res.text or ""
                coverage = res.coverage or {}
                extractor_ver = res.extractor_version or EXTRACTOR_VERSION
                for u in res.units:
                    tok_u = max(1, len(u.content) // 4) if u.content.strip() else 0
                    units.append((f"fu_{uuid.uuid4().hex}", u.unit_index, u.locator, u.unit_type, u.content, tok_u))
            except Exception as e:
                err_msg = str(e)[:500]
                async with aiosqlite.connect(DB_PATH) as db:
                    await db.execute(
                        "UPDATE project_file_versions SET status = 'error', error_message = ? WHERE id = ?",
                        (err_msg, target_version_id),
                    )
                    await db.commit()
                await _update_job(job_id, status="error", error=err_msg)
                if not has_existing_active:
                    await _set_file_status(file_id, "error", err_msg)
                return {"ok": False, "reason": "extract_failed", "error": str(e)}

        if not text or not text.strip():
            err_msg = "Arquivo sem texto extraível"
            async with aiosqlite.connect(DB_PATH) as db:
                await db.execute(
                    "UPDATE project_file_versions SET status = 'error', error_message = ? WHERE id = ?",
                    (err_msg, target_version_id),
                )
                await db.commit()
            await _update_job(job_id, status="error", error=err_msg)
            if not has_existing_active:
                await _set_file_status(file_id, "error", err_msg)
            return {"ok": False, "reason": "empty_text"}

        if not units:
            units.append((
                f"fu_{uuid.uuid4().hex}",
                0,
                "Conteúdo extraído",
                "text",
                text,
                max(1, len(text) // 4),
            ))
            coverage = coverage or {"status": "complete", "summary": "Texto completo disponível"}

        await _update_job(job_id, status="running", progress=40, total_items=100)

        file_type = resolve_file_type(mime_type, filename)
        chunk_records: list[tuple[str, Optional[str], Optional[str]]] = []  # text, unit_id, locator
        for u_id, _u_idx, loc, _u_type, u_content, _u_tok in units:
            sub_chunks = chunk_text(
                u_content,
                file_type=file_type,
                filename=filename,
            )
            for sc in sub_chunks:
                chunk_records.append((sc, u_id, loc))

        if not chunk_records:
            err_msg = "Nenhum chunk gerado"
            await _update_job(job_id, status="error", error=err_msg)
            if not has_existing_active:
                await _set_file_status(file_id, "error", err_msg)
            return {"ok": False, "reason": "no_chunks"}

        chunk_texts = [c[0] for c in chunk_records]
        if _RAG_DEBUG:
            lens = [len(c) for c in chunk_texts]
            logger.debug(
                "[projects-rag] index file=%r type=%s text_len=%s n_chunks=%s min=%s max=%s avg=%s",
                filename, file_type, len(text), len(chunk_texts),
                min(lens), max(lens), sum(lens) // len(lens),
            )

        await _update_job(job_id, status="running", progress=65, total_items=100)
        blobs = await embed_texts_async(chunk_texts)
        has_all_embeddings = bool(blobs) and all(b is not None for b in blobs)
        search_cap = "semantic_and_lexical" if has_all_embeddings else "lexical_only"
        extraction_status = coverage.get("status", "complete")
        coverage_json = json.dumps(coverage, ensure_ascii=False)
        token_count = max(1, len(text) // 4) if text.strip() else 0

        async with aiosqlite.connect(DB_PATH) as db:
            # Grava unidades e chunks da nova versão sem destruir a versão ativa até concluir
            await db.execute(
                "DELETE FROM file_units WHERE project_file_id = ? AND version_id = ?",
                (file_id, target_version_id),
            )
            for u_id, u_idx, loc, u_type, u_content, u_tok in units:
                await db.execute(
                    """INSERT INTO file_units
                       (id, project_file_id, version_id, unit_index, locator, unit_type, content, token_count)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (u_id, file_id, target_version_id, u_idx, loc, u_type, u_content, u_tok),
                )

            await db.execute(
                "DELETE FROM file_chunks WHERE project_file_id = ? AND (version_id = ? OR version_id IS NULL)",
                (file_id, target_version_id),
            )
            for i, ((c_text, u_id, loc), blob) in enumerate(zip(chunk_records, blobs)):
                await db.execute(
                    """INSERT INTO file_chunks
                       (id, project_file_id, chunk_text, chunk_index, embedding, version_id, unit_id, locator)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (str(uuid.uuid4()), file_id, c_text, i, blob, target_version_id, u_id, loc),
                )

            # Atualiza versão para pronta e faz troca atômica em project_files
            await db.execute(
                """UPDATE project_file_versions
                   SET extractor_version = ?, extracted_text = ?, coverage_json = ?,
                       status = 'ready', error_message = NULL, activated_at = datetime('now')
                   WHERE id = ?""",
                (extractor_ver, text, coverage_json, target_version_id),
            )
            await db.execute(
                """UPDATE project_files
                   SET active_version_id = ?, version_number = ?, file_hash = ?,
                       size_bytes = ?, file_size = ?, raw_path = ?, extracted_text = ?,
                       token_count = ?, extractor_version = ?, extraction_status = ?,
                       extraction_coverage_json = ?, search_capability = ?,
                       index_status = 'ready', index_error = NULL, indexed_at = datetime('now')
                   WHERE id = ?""",
                (
                    target_version_id,
                    ver_number,
                    ver_hash,
                    ver_size,
                    ver_size,
                    ver_raw_path,
                    text,
                    token_count,
                    extractor_ver,
                    extraction_status,
                    coverage_json,
                    search_cap,
                    file_id,
                ),
            )
            # Limpa chunks de versões anteriores apenas após a troca atômica
            await db.execute(
                "DELETE FROM file_chunks WHERE project_file_id = ? AND version_id != ?",
                (file_id, target_version_id),
            )
            await db.commit()

        await _update_job(job_id, status="ready", progress=100, total_items=100)
        logger.info(
            "[projects] indexed %r v%s: %s chunks capability=%s",
            filename, ver_number, len(chunk_texts), search_cap,
        )
        return {
            "ok": True,
            "chunks": len(chunk_texts),
            "version_id": target_version_id,
            "version_number": ver_number,
            "search_capability": search_cap,
            "extraction_status": extraction_status,
        }
    except Exception as e:
        err_msg = str(e)[:500]
        await _update_job(job_id, status="error", error=err_msg)
        if not has_existing_active:
            await _set_file_status(file_id, "error", err_msg)
        return {"ok": False, "reason": "exception", "error": str(e)}
    finally:
        async with _indexing_lock:
            _indexing_keys.discard(lock_key)


async def index_chat_turn(
    conversation_id: str,
    project_id: str,
    user_text: str,
    assistant_text: str,
    *,
    user_message_id: Optional[str] = None,
    assistant_message_id: Optional[str] = None,
    turn_index: Optional[int] = None,
) -> Optional[str]:
    """
    After a completed chat turn inside a project, embed Q+A segments into chat_chunks.
    Idempotent by (chat_session_id, user_message_id, segment_index) when IDs are supplied.
    """
    if not project_id or not conversation_id:
        return None
    user_text = (user_text or "").strip()
    assistant_text = (assistant_text or "").strip()
    if not user_text and not assistant_text:
        return None

    pair = f"Pergunta: {user_text}\nResposta: {assistant_text}"
    segments = chunk_text(pair, file_type="chat", chunk_size=2000, overlap=150) or [pair]
    content_hash = hashlib.sha256(pair.encode("utf-8")).hexdigest()

    async with aiosqlite.connect(DB_PATH) as db:
        if await _turn_learning_blocked(
            db, conversation_id, user_message_id, assistant_message_id
        ):
            if user_message_id:
                await db.execute(
                    "DELETE FROM chat_chunks WHERE chat_session_id = ? AND user_message_id = ? AND project_id = ?",
                    (conversation_id, user_message_id, project_id),
                )
                await db.commit()
            return None
        if user_message_id:
            async with db.execute(
                """SELECT id, content_hash FROM chat_chunks
                   WHERE chat_session_id = ? AND user_message_id = ? AND project_id = ?
                   ORDER BY segment_index ASC""",
                (conversation_id, user_message_id, project_id),
            ) as cur:
                existing = await cur.fetchall()
            if existing and len(existing) == len(segments) and all(r[1] == content_hash for r in existing):
                return existing[0][0]
            await db.execute(
                "DELETE FROM chat_chunks WHERE chat_session_id = ? AND user_message_id = ?",
                (conversation_id, user_message_id),
            )

        blobs = await embed_texts_async(segments)
        first_id = None
        for seg_idx, (seg_text, blob) in enumerate(zip(segments, blobs)):
            chunk_id = str(uuid.uuid4())
            if first_id is None:
                first_id = chunk_id
            await db.execute(
                """INSERT INTO chat_chunks
                   (id, chat_session_id, project_id, chunk_text, role, embedding,
                    user_message_id, assistant_message_id, turn_index, segment_index, content_hash)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    chunk_id,
                    conversation_id,
                    project_id,
                    seg_text,
                    "turn",
                    blob,
                    user_message_id,
                    assistant_message_id,
                    turn_index,
                    seg_idx,
                    content_hash,
                ),
            )
        await db.commit()
    return first_id


async def repair_project_chat_index(
    project_id: str,
    *,
    db_path: Optional[str] = None,
    batch_limit: int = 500,
) -> dict[str, Any]:
    """
    Reconstrução idempotente de `chat_chunks` a partir de `messages` para um projeto.
    - Remove chunks cujo vínculo atual em `conversations.project_id` não pertence mais ao projeto.
    - Emparelha mensagens estritamente dentro de cada conversa.
    - Executar duas vezes gera exatamente a mesma cobertura e contagens.
    """
    db_path = str(db_path or DB_PATH)
    if not project_id:
        return {"ok": False, "reason": "missing_project_id"}

    removed_stale = 0
    indexed_turns = 0
    skipped_existing = 0
    skipped_ineligible = 0

    async with aiosqlite.connect(db_path) as db:
        db.row_factory = aiosqlite.Row
        # 1. Remove chunks órfãos ou de conversas movidas para outro projeto
        cur = await db.execute(
            """DELETE FROM chat_chunks
               WHERE project_id = ?
                 AND NOT EXISTS (
                     SELECT 1 FROM conversations c
                     WHERE c.id = chat_chunks.chat_session_id
                       AND c.project_id = ?
                 )""",
            (project_id, project_id),
        )
        removed_stale += cur.rowcount or 0

        # 2. Remove chunks sem user_message_id legado para reconstruir com proveniência real
        cur_legacy = await db.execute(
            "DELETE FROM chat_chunks WHERE project_id = ? AND user_message_id IS NULL",
            (project_id,),
        )
        removed_stale += cur_legacy.rowcount or 0
        await db.commit()

        # 3. Lê conversas atuais vinculadas ao projeto
        async with db.execute(
            """SELECT id FROM conversations
               WHERE project_id = ?
               ORDER BY updated_at DESC""",
            (project_id,),
        ) as c_cur:
            conv_ids = [r["id"] for r in await c_cur.fetchall()]

        for conv_id in conv_ids:
            try:
                async with db.execute(
                    """SELECT id, role, content,
                              COALESCE(memory_eligible, 1) AS memory_eligible,
                              COALESCE(kind, '') AS kind
                       FROM messages
                       WHERE conversation_id = ? AND content IS NOT NULL AND TRIM(content) != ''
                       ORDER BY created_at ASC, rowid ASC
                       LIMIT ?""",
                    (conv_id, batch_limit),
                ) as m_cur:
                    msg_rows = await m_cur.fetchall()
            except Exception:
                async with db.execute(
                    """SELECT id, role, content
                       FROM messages
                       WHERE conversation_id = ? AND content IS NOT NULL AND TRIM(content) != ''
                       ORDER BY created_at ASC, rowid ASC
                       LIMIT ?""",
                    (conv_id, batch_limit),
                ) as m_cur:
                    msg_rows = await m_cur.fetchall()
            blocked_by_id = {
                str(r["id"]): (
                    (1 if r["memory_eligible"] is None else int(r["memory_eligible"])) == 0
                    if "memory_eligible" in r.keys()
                    else False
                )
                or (
                    str(r["kind"] or "") == "proactive"
                    if "kind" in r.keys()
                    else False
                )
                for r in msg_rows
            }

            # Emparelha turno a turno dentro desta conversa (inclusive pergunta sem resposta)
            turns: list[tuple[str, str, Optional[str], str, int]] = []
            pending_user: Optional[tuple[str, str]] = None
            t_idx = 0
            for r in msg_rows:
                role = r["role"]
                content = (r["content"] or "").strip()
                if role == "user":
                    if pending_user is not None:
                        turns.append((pending_user[0], pending_user[1], None, "", t_idx))
                        t_idx += 1
                    pending_user = (r["id"], content)
                elif role == "assistant" and pending_user is not None:
                    turns.append((pending_user[0], pending_user[1], r["id"], content, t_idx))
                    t_idx += 1
                    pending_user = None
            if pending_user is not None:
                turns.append((pending_user[0], pending_user[1], None, "", t_idx))

            for u_id, u_txt, a_id, a_txt, turn_no in turns:
                if blocked_by_id.get(str(u_id)) or (a_id and blocked_by_id.get(str(a_id))):
                    cur = await db.execute(
                        "DELETE FROM chat_chunks WHERE chat_session_id = ? AND user_message_id = ?",
                        (conv_id, u_id),
                    )
                    removed_stale += cur.rowcount or 0
                    skipped_ineligible += 1
                    continue
                pair = f"Pergunta: {u_txt}\nResposta: {a_txt}" if a_txt else f"Pergunta: {u_txt}"
                segments = chunk_text(pair, file_type="chat", chunk_size=2000, overlap=150) or [pair]
                content_hash = hashlib.sha256(pair.encode("utf-8")).hexdigest()

                async with db.execute(
                    """SELECT COUNT(*), MIN(content_hash)
                       FROM chat_chunks
                       WHERE chat_session_id = ? AND user_message_id = ? AND project_id = ?""",
                    (conv_id, u_id, project_id),
                ) as chk_cur:
                    chk_row = await chk_cur.fetchone()
                if chk_row and int(chk_row[0] or 0) == len(segments) and chk_row[1] == content_hash:
                    skipped_existing += 1
                    continue

                await db.execute(
                    "DELETE FROM chat_chunks WHERE chat_session_id = ? AND user_message_id = ?",
                    (conv_id, u_id),
                )
                blobs = await embed_texts_async(segments)
                for seg_idx, (seg_text, blob) in enumerate(zip(segments, blobs)):
                    await db.execute(
                        """INSERT INTO chat_chunks
                           (id, chat_session_id, project_id, chunk_text, role, embedding,
                            user_message_id, assistant_message_id, turn_index, segment_index, content_hash)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            str(uuid.uuid4()),
                            conv_id,
                            project_id,
                            seg_text,
                            "turn",
                            blob,
                            u_id,
                            a_id,
                            turn_no,
                            seg_idx,
                            content_hash,
                        ),
                    )
                indexed_turns += 1
        await db.commit()

    return {
        "ok": True,
        "project_id": project_id,
        "removed_stale": removed_stale,
        "indexed_turns": indexed_turns,
        "skipped_existing": skipped_existing,
        "skipped_ineligible": skipped_ineligible,
    }


async def retrieve_related_chats(
    query: str,
    project_id: str,
    exclude_conversation_id: Optional[str] = None,
    top_k: int = DEFAULT_TOP_K,
    threshold: float = DEFAULT_RETRIEVAL_THRESHOLD,
    request_context: Optional[Any] = None,
    user_id: Optional[str] = None,
) -> list[dict]:
    """Public API used by Context Builder — sibling chats only."""
    return await search_chat_chunks(
        project_id=project_id,
        query=query,
        exclude_conversation_id=exclude_conversation_id,
        top_k=top_k,
        threshold=threshold,
        request_context=request_context,
        user_id=user_id,
    )


def schedule_file_index(
    file_id: str,
    *,
    version_id: Optional[str] = None,
    job_id: Optional[str] = None,
) -> None:
    """Fire-and-forget background indexing."""
    try:
        loop = asyncio.get_running_loop()
        loop.create_task(index_project_file(file_id, version_id=version_id, job_id=job_id))
    except RuntimeError:
        asyncio.run(index_project_file(file_id, version_id=version_id, job_id=job_id))


async def recover_interrupted_project_jobs(db_path: Optional[str] = None) -> int:
    """Retoma trabalhos de indexação de arquivos pendentes/em execução após reinício."""
    db_path = str(db_path or DB_PATH)
    resumed = 0
    try:
        async with aiosqlite.connect(db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                """SELECT id, project_file_id, version_id
                   FROM project_index_jobs
                   WHERE status IN ('pending', 'running')
                   ORDER BY created_at ASC"""
            ) as cur:
                jobs = await cur.fetchall()
        for j in jobs:
            schedule_file_index(j["project_file_id"], version_id=j["version_id"], job_id=j["id"])
            resumed += 1
    except Exception as e:
        logger.warning("[projects] recover_interrupted_project_jobs warning: %s", e)
    return resumed
