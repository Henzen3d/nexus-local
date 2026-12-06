"""
CacheManager — Caching inteligente para NexusLocal
===================================================
Duas camadas:
  1. Exact  → SHA-256(model_id + messages) — hit em < 1ms
  2. Semantic → embedding do último prompt + cosine similarity — hit em ~5ms

Depende de fastembed (opcional).
  pip install fastembed

Se fastembed não estiver instalado, apenas o cache exato funciona.
"""

from backend.logging_config import get_logger

logger = get_logger(__name__)

import asyncio
import hashlib
import json
import uuid
import struct
from datetime import datetime, timedelta, timezone
from typing import Optional, NamedTuple, Any
import aiosqlite

from backend.database import DB_PATH

# ── numpy é a única dependência obrigatória para cosseno ──────────────────────
try:
    import numpy as np
    _HAS_NUMPY = True
except ImportError:
    _HAS_NUMPY = False

# ── Shared embedder (Cache + Projects RAG) via backend.projects.embedder ────────
# Module-level aliases kept for stats() / lazy-init callers in this file.

from backend.projects import embedder as _shared_embedder


def _sync_embedder_flags():
    """Mirror shared embedder state onto legacy names used by CacheManager.stats."""
    global _EMBEDDER, _EMBEDDER_INIT, _EMBEDDER_LOADING, _EMBEDDER_ERROR
    _EMBEDDER = _shared_embedder._EMBEDDER
    _EMBEDDER_INIT = _shared_embedder._EMBEDDER_INIT
    _EMBEDDER_LOADING = getattr(_shared_embedder, "_EMBEDDER_LOADING", False)
    _EMBEDDER_ERROR = _shared_embedder._EMBEDDER_ERROR


_EMBEDDER = None
_EMBEDDER_INIT = False
_EMBEDDER_LOADING = False
_EMBEDDER_ERROR: Optional[str] = None


def _init_embedder() -> Optional[object]:
    """Initialize shared fastembed instance (Projects + Cache)."""
    emb = _shared_embedder.init_embedder()
    _sync_embedder_flags()
    return emb


def _embedding_to_blob(vec) -> bytes:
    return _shared_embedder.embedding_to_blob(vec)


def _blob_to_embedding(blob: bytes):
    return _shared_embedder.blob_to_embedding(blob)


def _cosine_similarity(a, b) -> float:
    return _shared_embedder.cosine_similarity(a, b)


def _embed_text(text: str) -> Optional[bytes]:
    """Gera embedding de um texto e retorna como BLOB. Roda sync (thread pool)."""
    blob = _shared_embedder.embed_text(text)
    _sync_embedder_flags()
    return blob


def _estimate_tokens(text: str) -> int:
    """Estimativa rápida de tokens (chars / 4)."""
    return max(1, len(text) // 4)


# ── Resultado do cache ────────────────────────────────────────────────────────

class CacheHit(NamedTuple):
    response: str
    cache_type: str       # 'exact' | 'semantic'
    similarity: float     # 1.0 para exact, 0-1 para semantic
    entry_id: str
    token_est: int


# ── Cache Manager ─────────────────────────────────────────────────────────────

class CacheManager:

    @staticmethod
    def _db():
        return aiosqlite.connect(DB_PATH, timeout=10.0)

    # ── Settings ──────────────────────────────────────────────────────────────

    async def get_settings(self) -> dict:
        async with self._db() as db:
            async with db.execute("SELECT key, value FROM cache_settings") as cur:
                rows = await cur.fetchall()
        settings = {k: v for k, v in rows}
        return {
            "enabled":             settings.get("enabled", "true") == "true",
            "exact_enabled":       settings.get("exact_enabled", "true") == "true",
            "semantic_enabled":    settings.get("semantic_enabled", "true") == "true",
            "exact_ttl_hours":     int(settings.get("exact_ttl_hours", "168")),
            "semantic_ttl_hours":  int(settings.get("semantic_ttl_hours", "72")),
            "similarity_threshold": float(settings.get("similarity_threshold", "0.92")),
        }

    async def warmup(self) -> None:
        """Inicializa o embedder em background para acelerar a primeira query."""
        try:
            settings = await self.get_settings()
            if settings["enabled"] and settings["semantic_enabled"]:
                logger.info("🌀 Warm-up: Inicializando o embedder em background...")
                loop = asyncio.get_running_loop()
                await loop.run_in_executor(None, _init_embedder)
        except Exception as e:
            logger.error("⚠️  Erro no warm-up do embedder:", exc_info=e)

    async def update_settings(self, updates: dict) -> None:
        async with self._db() as db:
            for k, v in updates.items():
                await db.execute(
                    "INSERT OR REPLACE INTO cache_settings (key, value) VALUES (?, ?)",
                    (k, str(v).lower() if isinstance(v, bool) else str(v)),
                )
            await db.commit()

        # Se habilitou cache semântico, faz warm-up em background
        if updates.get("semantic_enabled") is True or updates.get("enabled") is True:
            settings = await self.get_settings()
            if settings["enabled"] and settings["semantic_enabled"] and not _EMBEDDER_INIT and not _EMBEDDER_LOADING:
                asyncio.create_task(self.warmup())

    # ── Public: get ───────────────────────────────────────────────────────────

    @staticmethod
    def _semantic_prompt_key(prompt_text: str, context_fingerprint: str | None) -> str:
        """
        Namespace semantic embeddings by memory/profile fingerprint so a hit
        for user A (or memory state M1) cannot serve user B / state M2.
        Exact cache already hashes full messages (incl. system + memory block).
        """
        if context_fingerprint:
            return f"[mem:{context_fingerprint}]\n{prompt_text}"
        return prompt_text

    async def get(
        self,
        model_id: str,
        messages: list[dict],
        context_fingerprint: str | None = None,
        request_context: Any | None = None,
        user_id: str | None = None,
    ) -> Optional[CacheHit]:
        settings = await self.get_settings()

        if not settings["enabled"]:
            return None

        # 1. Exact cache (full messages already include injected system/memory)
        if settings["exact_enabled"]:
            hit = await self._get_exact(
                model_id, messages, settings["exact_ttl_hours"], user_id=user_id
            )
            if hit:
                return hit

        # 2. Semantic cache — Gate JEV Fast:
        # Apenas roda busca semântica se for a primeira pergunta do usuário (não follow-up).
        # Follow-ups (ex: "continue", "e o ponto 2?") dependem de mensagens anteriores
        # do assistente e não devem receber respostas descontextualizadas de cache semântico.
        user_messages = [m for m in messages if m.get("role") == "user"]
        is_follow_up = len(user_messages) > 1

        # Semantic cache rows are user-scoped. Do not query legacy/global rows
        # when the caller has no authenticated user identity.
        if settings["semantic_enabled"] and _HAS_NUMPY and not is_follow_up and user_id:
            last_user = user_messages[-1].get("content") if user_messages else None
            if last_user:
                if not isinstance(last_user, str):
                    # Multimodal parts: join text segments only
                    if isinstance(last_user, list):
                        last_user = " ".join(
                            p.get("text", "") for p in last_user
                            if isinstance(p, dict) and p.get("type") == "text"
                        )
                    else:
                        last_user = str(last_user)
                clean_query = last_user.strip()
                semantic_key = self._semantic_prompt_key(clean_query, context_fingerprint)
                hit = await self._get_semantic(
                    model_id,
                    semantic_key,
                    settings["similarity_threshold"],
                    settings["semantic_ttl_hours"],
                    request_context=request_context,
                    user_id=user_id,
                    context_fingerprint=context_fingerprint,
                    query_text=clean_query,
                )
                if hit:
                    return hit

        return None

    # ── Public: set ───────────────────────────────────────────────────────────

    async def set(
        self,
        model_id: str,
        messages: list[dict],
        response: str,
        context_fingerprint: str | None = None,
        user_id: str | None = None,
        request_context: Any | None = None,
    ) -> None:
        settings = await self.get_settings()
        if not settings["enabled"]:
            return

        token_est = _estimate_tokens(response)

        # Exact cache entry
        if settings["exact_enabled"]:
            await self._set_exact(model_id, messages, response, token_est, user_id=user_id)

        # Semantic cache entry (apenas primeiro turno)
        user_messages = [m for m in messages if m.get("role") == "user"]
        if settings["semantic_enabled"] and _HAS_NUMPY and len(user_messages) <= 1 and user_id:
            last_user = user_messages[-1].get("content") if user_messages else None
            if last_user:
                if not isinstance(last_user, str):
                    if isinstance(last_user, list):
                        last_user = " ".join(
                            p.get("text", "") for p in last_user
                            if isinstance(p, dict) and p.get("type") == "text"
                        )
                    else:
                        last_user = str(last_user)
                clean_query = last_user.strip()
                semantic_key = self._semantic_prompt_key(clean_query, context_fingerprint)
                blob = None
                # Reutiliza o embedding em RAM já computado por RequestContext para a query
                if request_context and hasattr(request_context, "get_embedding"):
                    blob = await request_context.get_embedding(clean_query)
                if blob is None:
                    loop = asyncio.get_event_loop()
                    blob = await loop.run_in_executor(None, _embed_text, clean_query)
                if blob:
                    await self._set_semantic(
                        model_id, semantic_key, blob, response, token_est, user_id=user_id
                    )

    # ── Public: stats ─────────────────────────────────────────────────────────

    async def stats(self) -> dict:
        async with self._db() as db:
            async with db.execute(
                """SELECT COUNT(*), COALESCE(SUM(hits),0), COALESCE(SUM(token_est * hits),0)
                   FROM cache_exact"""
            ) as cur:
                exact_count, exact_hits, exact_tokens = await cur.fetchone()

            async with db.execute(
                """SELECT COUNT(*), COALESCE(SUM(hits),0), COALESCE(SUM(token_est * hits),0)
                   FROM cache_semantic"""
            ) as cur:
                sem_count, sem_hits, sem_tokens = await cur.fetchone()

        # Determinar status detalhado do embedder
        _sync_embedder_flags()
        global _EMBEDDER_INIT, _EMBEDDER_LOADING, _EMBEDDER_ERROR

        settings = await self.get_settings()
        embedder_ready = _EMBEDDER_INIT and _EMBEDDER is not None
        embedder_error = _EMBEDDER_ERROR


        if not _EMBEDDER_INIT and not _EMBEDDER_LOADING:
            # Tenta verificar se fastembed está instalado sem inicializar o modelo pesado
            try:
                from fastembed import TextEmbedding

                # Se está instalado e cache semântico está ativo, inicia warm-up em background
                if settings["enabled"] and settings["semantic_enabled"]:
                    embedder_error = "Carregando modelo de cache semântico em background..."
                    asyncio.create_task(self.warmup())
                else:
                    embedder_error = "fastembed instalado. Ative o cache semântico para carregar."
            except ImportError:
                # Não instalado (deixa frontend cair no padrão t('tools.embedderMissing'))
                embedder_error = None
        elif _EMBEDDER_LOADING:
            embedder_error = "Carregando modelo de cache semântico em background..."

        return {
            "exact": {
                "entries": exact_count,
                "hits": exact_hits,
                "tokens_saved": exact_tokens,
            },
            "semantic": {
                "entries": sem_count,
                "hits": sem_hits,
                "tokens_saved": sem_tokens,
                "embedder_ready": embedder_ready,
                "embedder_error": embedder_error,
            },
            "total_hits": (exact_hits or 0) + (sem_hits or 0),
            "total_tokens_saved": (exact_tokens or 0) + (sem_tokens or 0),
        }


    async def list_entries(self, cache_type: str = "exact", limit: int = 50) -> list:
        table = "cache_exact" if cache_type == "exact" else "cache_semantic"
        async with self._db() as db:
            col = "hash" if cache_type == "exact" else "prompt_text"
            async with db.execute(
                f"""SELECT id, {col}, model_id, hits, token_est, created_at, last_hit
                    FROM {table} ORDER BY hits DESC LIMIT ?""",
                (limit,),
            ) as cur:
                rows = await cur.fetchall()
        return [
            {
                "id": r[0],
                "key": r[1][:80] + "…" if len(r[1]) > 80 else r[1],
                "model_id": r[2],
                "hits": r[3],
                "token_est": r[4],
                "created_at": r[5],
                "last_hit": r[6],
            }
            for r in rows
        ]

    async def delete_entry(self, entry_id: str, cache_type: str) -> None:
        table = "cache_exact" if cache_type == "exact" else "cache_semantic"
        async with self._db() as db:
            await db.execute(f"DELETE FROM {table} WHERE id = ?", (entry_id,))
            await db.commit()

    async def clear_all(self) -> None:
        async with self._db() as db:
            await db.execute("DELETE FROM cache_exact")
            await db.execute("DELETE FROM cache_semantic")
            await db.commit()

    async def invalidate_user_cache(self, user_id: str) -> None:
        """Remove cache entries belonging to ``user_id`` (or unscoped legacy exact rows)."""
        if not user_id:
            return
        try:
            async with self._db() as db:
                await db.execute("DELETE FROM cache_semantic WHERE user_id = ?", (user_id,))
                try:
                    await db.execute(
                        "DELETE FROM cache_exact WHERE user_id = ? OR user_id IS NULL",
                        (user_id,),
                    )
                except Exception:
                    await db.execute("DELETE FROM cache_exact")
                await db.commit()
        except Exception as e:
            logger.debug("[CacheManager] invalidate_user_cache skipped: %s", type(e).__name__)

    @staticmethod
    def _utc_cutoff(hours: int) -> str:
        """Retorna timestamp UTC no formato 'YYYY-MM-DD HH:MM:SS' idêntico ao datetime('now') do SQLite."""
        return (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")

    async def clear_expired(self) -> dict:
        settings = await self.get_settings()
        cutoff_exact = self._utc_cutoff(settings["exact_ttl_hours"])
        cutoff_sem = self._utc_cutoff(settings["semantic_ttl_hours"])
        async with self._db() as db:
            async with db.execute(
                "DELETE FROM cache_exact WHERE created_at < ?", (cutoff_exact,)
            ) as cur:
                exact_del = cur.rowcount
            async with db.execute(
                "DELETE FROM cache_semantic WHERE created_at < ?", (cutoff_sem,)
            ) as cur:
                sem_del = cur.rowcount
            await db.commit()
        return {"exact_deleted": exact_del, "semantic_deleted": sem_del}

    # ── Fusion isolated exact cache (F-08) ───────────────────────────────────

    FUSION_EXACT_NAMESPACE = "fusion:exact:v1"

    async def get_exact_fusion(
        self,
        judge_model_id: str,
        payload: dict,
        *,
        user_id: str | None = None,
    ) -> Optional[CacheHit]:
        """Consulta restrita ao cache exato isolado do Modo Fusion (nunca semântico)."""
        if not user_id:
            return None
        settings = await self.get_settings()
        if not settings["enabled"] or not settings["exact_enabled"]:
            return None
        ns_model = f"{self.FUSION_EXACT_NAMESPACE}:{judge_model_id}"
        return await self._get_exact(
            ns_model,
            [payload],
            settings["exact_ttl_hours"],
            user_id=user_id,
        )

    async def set_exact_fusion(
        self,
        judge_model_id: str,
        payload: dict,
        response_json: str,
        *,
        user_id: str | None = None,
    ) -> None:
        """Grava entrada versionada no cache exato isolado do Modo Fusion."""
        if not user_id or not response_json:
            return
        settings = await self.get_settings()
        if not settings["enabled"] or not settings["exact_enabled"]:
            return
        ns_model = f"{self.FUSION_EXACT_NAMESPACE}:{judge_model_id}"
        token_est = _estimate_tokens(response_json)
        await self._set_exact(
            ns_model,
            [payload],
            response_json,
            token_est,
            user_id=user_id,
        )

    # ── Private: exact ────────────────────────────────────────────────────────

    def _hash_messages(self, model_id: str, messages: list, user_id: str | None = None) -> str:
        prefix = f"{user_id}:" if user_id else ""
        key = prefix + model_id + json.dumps(messages, ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(key.encode()).hexdigest()

    async def _get_exact(
        self, model_id: str, messages: list, ttl_hours: int, user_id: str | None = None
    ) -> Optional[CacheHit]:
        h = self._hash_messages(model_id, messages, user_id=user_id)
        cutoff = self._utc_cutoff(ttl_hours)

        async with self._db() as db:
            async with db.execute(
                """SELECT id, response, token_est FROM cache_exact
                   WHERE hash = ? AND model_id = ? AND created_at > ?
                   LIMIT 1""",
                (h, model_id, cutoff),
            ) as cur:
                row = await cur.fetchone()

            if not row:
                return None

            await db.execute(
                "UPDATE cache_exact SET hits=hits+1, last_hit=datetime('now') WHERE id=?",
                (row[0],),
            )
            await db.commit()

        return CacheHit(
            response=row[1],
            cache_type="exact",
            similarity=1.0,
            entry_id=row[0],
            token_est=row[2],
        )

    async def _set_exact(
        self, model_id: str, messages: list, response: str, token_est: int, user_id: str | None = None
    ) -> None:
        h = self._hash_messages(model_id, messages, user_id=user_id)
        async with self._db() as db:
            # Skip if already exists (upsert via hits+1)
            async with db.execute(
                "SELECT id FROM cache_exact WHERE hash=? AND model_id=?", (h, model_id)
            ) as cur:
                existing = await cur.fetchone()
            if existing:
                return
            try:
                await db.execute(
                    """INSERT INTO cache_exact (id, hash, model_id, response, token_est, user_id)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (str(uuid.uuid4()), h, model_id, response, token_est, user_id),
                )
            except Exception:
                await db.execute(
                    """INSERT INTO cache_exact (id, hash, model_id, response, token_est)
                       VALUES (?, ?, ?, ?, ?)""",
                    (str(uuid.uuid4()), h, model_id, response, token_est),
                )
            await db.commit()

    # ── Private: semantic ─────────────────────────────────────────────────────

    async def _get_semantic(
        self,
        model_id: str,
        prompt_text: str,
        threshold: float,
        ttl_hours: int,
        request_context: Any | None = None,
        user_id: str | None = None,
        context_fingerprint: str | None = None,
        query_text: str | None = None,
    ) -> Optional[CacheHit]:
        cutoff = self._utc_cutoff(ttl_hours)
        fp = hashlib.sha256(prompt_text.strip().encode("utf-8")).hexdigest()
        scope_prefix = f"[mem:{context_fingerprint}]\n" if context_fingerprint else None
        scope_clause = (
            "substr(prompt_text, 1, ?) = ?"
            if scope_prefix
            else "prompt_text NOT LIKE '[mem:%'"
        )
        scope_params = (len(scope_prefix), scope_prefix) if scope_prefix else ()

        # JEV Fast Passo 1: Busca exata pelo hash SHA256 antes do embedding (0.001ms)
        try:
            async with self._db() as db:
                async with db.execute(
                    f"""SELECT id, response, token_est FROM cache_semantic
                       WHERE model_id = ? AND user_id = ? AND fingerprint = ? AND created_at > ?
                         AND {scope_clause}
                       LIMIT 1""",
                    (model_id, user_id, fp, cutoff, *scope_params),
                ) as cur:
                    exact_hit = await cur.fetchone()
                    if exact_hit:
                        await db.execute(
                            "UPDATE cache_semantic SET hits=hits+1, last_hit=datetime('now') WHERE id=?",
                            (exact_hit[0],),
                        )
                        await db.commit()
                        return CacheHit(
                            response=exact_hit[1],
                            cache_type="semantic",
                            similarity=1.0,
                            entry_id=exact_hit[0],
                            token_est=exact_hit[2] or 0,
                        )
        except Exception as e:
            logger.debug("[cache_semantic] exact hash check bypass: %s", e)

        # JEV Fast Passo 2: Obter embedding da query limpa (reutiliza em 0ms do request_context)
        embed_target = (query_text or prompt_text).strip()
        blob = None
        if request_context and hasattr(request_context, "get_embedding"):
            blob = await request_context.get_embedding(embed_target)

        if blob is None:
            loop = asyncio.get_event_loop()
            blob = await loop.run_in_executor(None, _embed_text, embed_target)

        if blob is None:
            return None

        query_vec = _blob_to_embedding(blob)

        # Load all candidates for this model
        async with self._db() as db:
            async with db.execute(
                f"""SELECT id, embedding, response, token_est FROM cache_semantic
                   WHERE model_id = ? AND user_id = ? AND created_at > ?
                     AND {scope_clause}""",
                (model_id, user_id, cutoff, *scope_params),
            ) as cur:
                rows = await cur.fetchall()

        if not rows:
            return None

        # Vectorized cosine similarity — fast even for 10k entries
        best_sim = 0.0
        best_row = None
        for row in rows:
            vec = _blob_to_embedding(row[1])
            sim = _cosine_similarity(query_vec, vec)
            if sim > best_sim:
                best_sim = sim
                best_row = row

        if best_sim < threshold or best_row is None:
            return None

        # Update hit counter
        async with self._db() as db:
            await db.execute(
                """UPDATE cache_semantic
                   SET hits=hits+1, last_hit=datetime('now'), similarity=?
                   WHERE id=?""",
                (best_sim, best_row[0]),
            )
            await db.commit()

        return CacheHit(
            response=best_row[2],
            cache_type="semantic",
            similarity=best_sim,
            entry_id=best_row[0],
            token_est=best_row[3],
        )

    async def _set_semantic(
        self,
        model_id: str,
        prompt_text: str,
        embedding_blob: bytes,
        response: str,
        token_est: int,
        user_id: Optional[str] = None,
    ) -> None:
        fp = hashlib.sha256(prompt_text.strip().encode("utf-8")).hexdigest()
        async with self._db() as db:
            # Avoid near-duplicate entries: if very similar already exists, skip
            async with db.execute(
                """SELECT id FROM cache_semantic
                   WHERE model_id = ? AND user_id = ? AND (prompt_text = ? OR fingerprint = ?)
                   LIMIT 1""",
                (model_id, user_id, prompt_text, fp),
            ) as cur:
                if await cur.fetchone():
                    return
            await db.execute(
                """INSERT INTO cache_semantic
                   (id, prompt_text, fingerprint, user_id, embedding, response, model_id, token_est)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (str(uuid.uuid4()), prompt_text, fp, user_id, embedding_blob, response, model_id, token_est),
            )
            await db.commit()


# Singleton
cache_manager = CacheManager()
