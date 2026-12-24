"""
Vector store for Projects RAG.

Uses BLOB float32 embeddings in SQLite + cosine similarity (same proven approach
as the semantic cache). Hybrid retrieval blends dense (embedding) scores with a
lightweight lexical score so exact technical terms (timeout, 1500, column names)
surface even when pure semantic similarity is weak.

Namespaces:
  - project_id:file  → file_chunks
  - project_id:chat  → chat_chunks
"""

from __future__ import annotations

import math
import re
from collections import Counter
from typing import Optional, Any

import aiosqlite

from backend.database import DB_PATH
from backend.projects.embedder import (
    blob_to_embedding,
    cosine_similarity,
    embed_text_async,
    is_embedder_ready,
)

from backend.logging_config import get_logger

logger = get_logger(__name__)

# Projects RAG threshold — 0.75 era rígido demais para queries curtas
# ("comente os arquivos anexos") e modelos multilingual; 0.38 recupera
# trechos úteis sem poluir demais (hybrid lexical recovers exact terms).
DEFAULT_RETRIEVAL_THRESHOLD = 0.38
# 4–6 chunks: enough recall without blowing free-tier TPM (budget still hard-caps)
DEFAULT_TOP_K = 6

# Hybrid blend: final = α * dense + (1-α) * lexical
_DENSE_WEIGHT = 0.65
_LEXICAL_WEIGHT = 0.35
# Soft floor so strong keyword hits can enter even with modest cosine
_LEXICAL_BOOST_THRESHOLD = 0.55

_TOKEN_RE = re.compile(r"[a-zA-ZÀ-ÿ0-9_]{2,}")
_SQLITE_VEC_TRIED = False
_SQLITE_VEC_OK = False


def try_load_sqlite_vec(conn) -> bool:
    """Best-effort load of sqlite-vec extension. Returns True if available."""
    global _SQLITE_VEC_TRIED, _SQLITE_VEC_OK
    if _SQLITE_VEC_TRIED:
        return _SQLITE_VEC_OK
    _SQLITE_VEC_TRIED = True
    try:
        import sqlite_vec  # type: ignore


        conn.enable_load_extension(True)
        sqlite_vec.load(conn)
        conn.enable_load_extension(False)
        _SQLITE_VEC_OK = True
        logger.info("✅ sqlite-vec carregado")
    except Exception:
        _SQLITE_VEC_OK = False
    return _SQLITE_VEC_OK


def _tokenize(text: str) -> list[str]:
    if not text:
        return []
    return [t.lower() for t in _TOKEN_RE.findall(text)]


def _lexical_score(query_tokens: list[str], doc_text: str) -> float:
    """
    Lightweight BM25-ish / coverage score in [0, 1].
    Rewards exact term hits and multi-term coverage without external deps.
    """
    if not query_tokens or not doc_text:
        return 0.0
    doc_tokens = _tokenize(doc_text)
    if not doc_tokens:
        return 0.0

    doc_tf = Counter(doc_tokens)
    doc_len = len(doc_tokens)
    # Unique query terms (preserve multi-hit weight lightly via tf)
    q_unique = list(dict.fromkeys(query_tokens))
    if not q_unique:
        return 0.0

    hit = 0.0
    covered = 0
    for t in q_unique:
        tf = doc_tf.get(t, 0)
        if tf <= 0:
            continue
        covered += 1
        # log tf saturation
        hit += 1.0 + math.log(1.0 + tf)

    coverage = covered / len(q_unique)
    # Length-normalized density of hits
    density = hit / (1.0 + math.log(1.0 + doc_len / 40.0))
    # Blend coverage (main) with density, clamp
    score = 0.7 * coverage + 0.3 * min(1.0, density / max(1.0, len(q_unique)))
    return max(0.0, min(1.0, score))


def _hybrid_score(dense: float, lexical: float) -> float:
    return _DENSE_WEIGHT * dense + _LEXICAL_WEIGHT * lexical


def _passes_threshold(dense: float, lexical: float, hybrid: float, threshold: float) -> bool:
    if hybrid >= threshold:
        return True
    # Strong exact-term match can admit a chunk with weaker embedding score
    if lexical >= _LEXICAL_BOOST_THRESHOLD and dense >= max(0.15, threshold * 0.4):
        return True
    return False


async def search_file_chunks(
    project_id: str,
    query: str,
    top_k: int = DEFAULT_TOP_K,
    threshold: float = DEFAULT_RETRIEVAL_THRESHOLD,
    request_context: Optional[Any] = None,
    query_blob: Optional[bytes] = None,
) -> list[dict]:
    """Retrieve top-K file chunks for a project (hybrid dense + lexical, with lexical fallback)."""
    q_blob = query_blob
    if not q_blob and (is_embedder_ready() or await embed_text_async("x")):
        if request_context and hasattr(request_context, "get_embedding"):
            q_blob = await request_context.get_embedding(query)
        else:
            q_blob = await embed_text_async(query)

    q_vec = blob_to_embedding(q_blob) if q_blob else None
    q_tokens = _tokenize(query)

    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        try:
            async with db.execute(
                """
                SELECT fc.id, fc.chunk_text, fc.chunk_index, fc.embedding,
                       fc.version_id, fc.locator,
                       pf.filename, pf.id AS file_id, pf.version_number, pf.active_version_id
                FROM file_chunks fc
                JOIN project_files pf ON pf.id = fc.project_file_id
                WHERE pf.project_id = ?
                  AND pf.index_status = 'ready'
                  AND (fc.version_id IS NULL OR pf.active_version_id IS NULL OR fc.version_id = pf.active_version_id)
                """,
                (project_id,),
            ) as cur:
                rows = await cur.fetchall()
        except Exception:
            async with db.execute(
                """
                SELECT fc.id, fc.chunk_text, fc.chunk_index, fc.embedding,
                       pf.filename, pf.id AS file_id
                FROM file_chunks fc
                JOIN project_files pf ON pf.id = fc.project_file_id
                WHERE pf.project_id = ? AND pf.index_status = 'ready'
                """,
                (project_id,),
            ) as cur:
                rows = await cur.fetchall()

    scored: list[dict] = []
    for r in rows:
        emb = r["embedding"]
        lexical = _lexical_score(q_tokens, r["chunk_text"] or "")
        if q_vec is not None and emb:
            dense = cosine_similarity(q_vec, blob_to_embedding(emb))
            hybrid = _hybrid_score(dense, lexical)
            admitted = _passes_threshold(dense, lexical, hybrid, threshold)
            source = "file"
        else:
            dense = 0.0
            hybrid = lexical
            admitted = lexical >= max(0.15, threshold * 0.5) if q_tokens else False
            source = "file_lexical"

        if admitted:
            scored.append(
                {
                    "id": r["id"],
                    "chunk_text": r["chunk_text"],
                    "chunk_index": r["chunk_index"],
                    "filename": r["filename"],
                    "file_id": r["file_id"],
                    "version_id": r["version_id"] if "version_id" in r.keys() else None,
                    "version_number": r["version_number"] if "version_number" in r.keys() else 1,
                    "locator": r["locator"] if "locator" in r.keys() else None,
                    "score": hybrid,
                    "score_dense": dense,
                    "score_lexical": lexical,
                    "source": source,
                }
            )
    scored.sort(key=lambda x: x["score"], reverse=True)
    return scored[: max(1, top_k)]


async def search_chat_chunks(
    project_id: str,
    query: str,
    exclude_conversation_id: Optional[str] = None,
    top_k: int = DEFAULT_TOP_K,
    threshold: float = DEFAULT_RETRIEVAL_THRESHOLD,
    request_context: Optional[Any] = None,
    query_blob: Optional[bytes] = None,
    user_id: Optional[str] = None,
) -> list[dict]:
    """
    Retrieve top-K sibling chat chunks for a project (hybrid dense + lexical).
    Always validates current conversation ownership and project_id link in SQL.
    """
    q_blob = query_blob
    if not q_blob:
        if request_context and hasattr(request_context, "get_embedding"):
            q_blob = await request_context.get_embedding(query)
        else:
            q_blob = await embed_text_async(query)

    if not q_blob:
        return []
    q_vec = blob_to_embedding(q_blob)
    q_tokens = _tokenize(query)

    where_clauses = [
        "c.project_id = ?",
        "cc.project_id = c.project_id",
        "p.archived = 0",
        "cc.embedding IS NOT NULL",
        # Etapa 03: chunks de turnos sem memória pessoal (ou proativos) não
        # voltam como contexto aprendido do projeto. Fonte ausente (chunk
        # legado) segue visível via COALESCE em LEFT JOIN.
        "COALESCE(um.memory_eligible, 1) <> 0",
        "COALESCE(am.memory_eligible, 1) <> 0",
        "COALESCE(um.kind, '') <> 'proactive'",
        "COALESCE(am.kind, '') <> 'proactive'",
    ]
    params: list[Any] = [project_id]
    if user_id is not None:
        where_clauses.extend(["c.user_id = ?", "p.user_id = ?"])
        params.extend([user_id, user_id])
    if exclude_conversation_id:
        where_clauses.append("cc.chat_session_id != ?")
        params.append(exclude_conversation_id)

    sql = f"""
        SELECT cc.id, cc.chat_session_id, cc.chunk_text, cc.role, cc.embedding, cc.created_at,
               cc.user_message_id, cc.assistant_message_id, c.title AS conversation_title
        FROM chat_chunks cc
        JOIN conversations c ON c.id = cc.chat_session_id
        JOIN projects p ON p.id = c.project_id
        LEFT JOIN messages um ON um.id = cc.user_message_id
        LEFT JOIN messages am ON am.id = cc.assistant_message_id
        WHERE {' AND '.join(where_clauses)}
    """

    try:
        async with aiosqlite.connect(DB_PATH) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(sql, params) as cur:
                rows = await cur.fetchall()
    except Exception as exc:
        # Esquemas legados sem memory_eligible/kind: mantém a recuperação antiga.
        if not any(
            token in str(exc).lower()
            for token in ("memory_eligible", "kind", "no such column")
        ):
            raise
        legacy_clauses = [
            c
            for c in where_clauses
            if "memory_eligible" not in c and ".kind" not in c
        ]
        legacy_sql = f"""
            SELECT cc.id, cc.chat_session_id, cc.chunk_text, cc.role, cc.embedding, cc.created_at,
                   cc.user_message_id, cc.assistant_message_id, c.title AS conversation_title
            FROM chat_chunks cc
            JOIN conversations c ON c.id = cc.chat_session_id
            JOIN projects p ON p.id = c.project_id
            WHERE {' AND '.join(legacy_clauses)}
        """
        async with aiosqlite.connect(DB_PATH) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(legacy_sql, params) as cur:
                rows = await cur.fetchall()

    scored: list[dict] = []
    for r in rows:
        emb = r["embedding"]
        if not emb:
            continue
        dense = cosine_similarity(q_vec, blob_to_embedding(emb))
        lexical = _lexical_score(q_tokens, r["chunk_text"] or "")
        hybrid = _hybrid_score(dense, lexical)
        if _passes_threshold(dense, lexical, hybrid, threshold):
            msg_id = r["user_message_id"] or r["assistant_message_id"]
            scored.append(
                {
                    "id": r["id"],
                    "chunk_text": r["chunk_text"],
                    "role": r["role"],
                    "conversation_id": r["chat_session_id"],
                    "conversation_title": r["conversation_title"] or "Conversa sem título",
                    "message_id": msg_id,
                    "user_message_id": r["user_message_id"],
                    "assistant_message_id": r["assistant_message_id"],
                    "author_role": "user" if r["user_message_id"] else r["role"],
                    "created_at": r["created_at"],
                    "score": hybrid,
                    "score_dense": dense,
                    "score_lexical": lexical,
                    "source": "chat",
                }
            )
    scored.sort(key=lambda x: x["score"], reverse=True)
    return scored[: max(1, top_k)]
