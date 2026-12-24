"""
Shared embedding engine for Cache Semântico and Projects RAG.

Uses fastembed (ONNX, no PyTorch) with the same multilingual MiniLM model
as the semantic cache so a single model download is reused.
"""

from __future__ import annotations

import asyncio
import os
import threading
import time
from pathlib import Path
from typing import Optional

from backend.logging_config import get_logger

logger = get_logger(__name__)

try:
    import numpy as np

    _HAS_NUMPY = True
except ImportError:
    _HAS_NUMPY = False

# Shared singleton — also used by cache.manager after re-export
_EMBEDDER = None
_EMBEDDER_INIT = False
_EMBEDDER_LOADING = False
_EMBEDDER_ERROR: Optional[str] = None

_LOAD_LOCK = threading.Lock()
_RETRY_DELAYS = (60, 300, 900, 3600)
_retry_at = 0.0
_failures = 0

# Keep in sync with cache.manager historical choice (multilingual)
DEFAULT_MODEL = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"


def get_embedder_error() -> Optional[str]:
    return _EMBEDDER_ERROR


def is_embedder_ready() -> bool:
    return _EMBEDDER is not None and _HAS_NUMPY


def embedder_state() -> str:
    if _EMBEDDER_LOADING:
        return "loading"
    if is_embedder_ready():
        return "ready"
    if _retry_at:
        return "retrying"
    return "missing" if _EMBEDDER_INIT else "idle"


def _load_model(model_name):
    from fastembed import TextEmbedding

    cache = os.environ.get("FASTEMBED_CACHE_PATH")
    if cache and Path(cache).is_dir() and any(Path(cache).iterdir()):
        try:
            return TextEmbedding(model_name=model_name, local_files_only=True)
        except (OSError, ValueError, RuntimeError):
            # Cache incompleto. O carregador padrão também respeita HF_HUB_OFFLINE.
            logger.info("Modelo local indisponível. Tentando o carregador padrão.")
    return TextEmbedding(model_name=model_name)


def init_embedder(model_name: str = DEFAULT_MODEL, *, retry: bool = False) -> Optional[object]:
    """Só o supervisor de startup repete tentativas. Consumidores nunca esperam pelo lock."""
    global _EMBEDDER, _EMBEDDER_INIT, _EMBEDDER_LOADING, _EMBEDDER_ERROR
    global _retry_at, _failures
    if _EMBEDDER_INIT:
        return _EMBEDDER
    if not _LOAD_LOCK.acquire(blocking=False):
        return None
    try:
        if _EMBEDDER_INIT:
            return _EMBEDDER
        if _retry_at and (not retry or time.monotonic() < _retry_at):
            return None
        _EMBEDDER_LOADING = True
        try:
            if not _HAS_NUMPY:
                raise ImportError
            candidate = _load_model(model_name)
            vector = next(iter(candidate.embed(["warmup"])))
            if not np.size(vector) or not np.isfinite(vector).all():
                raise ValueError("embedding inválido")
        except ImportError:
            _EMBEDDER_ERROR = "Dependência do FastEmbed indisponível."
            _EMBEDDER_INIT = True
            _retry_at = 0.0
            logger.warning(_EMBEDDER_ERROR)
            return None
        except Exception as error:
            delay = _RETRY_DELAYS[min(_failures, len(_RETRY_DELAYS) - 1)]
            _failures += 1
            _retry_at = time.monotonic() + delay
            _EMBEDDER_ERROR = "FastEmbed indisponível. Nova tentativa automática agendada."
            logger.warning("FastEmbed indisponível (%s). Nova tentativa em %ds", type(error).__name__, delay)
            return None
        _EMBEDDER = candidate
        _EMBEDDER_INIT = True
        _EMBEDDER_ERROR = None
        _retry_at = 0.0
        _failures = 0
        logger.info("Embedder pronto (%s)", model_name)
        return candidate
    finally:
        _EMBEDDER_LOADING = False
        _LOAD_LOCK.release()


def warm_up_embedder(model_name: str = DEFAULT_MODEL) -> bool:
    return init_embedder(model_name, retry=True) is not None


async def warm_up_embedder_async(model_name: str = DEFAULT_MODEL) -> bool:
    return await asyncio.to_thread(warm_up_embedder, model_name)


async def recover_embedder() -> bool:
    """Uma tarefa por processo. Espera cancelável, sem download na requisição."""
    while not await warm_up_embedder_async():
        if _EMBEDDER_LOADING or _LOAD_LOCK.locked():
            await asyncio.sleep(1)
        elif _retry_at:
            await asyncio.sleep(max(0, _retry_at - time.monotonic()))
        else:
            return is_embedder_ready()
    return True


def embedding_to_blob(vec) -> bytes:
    arr = np.array(vec, dtype=np.float32)
    return arr.tobytes()


def blob_to_embedding(blob: bytes):
    return np.frombuffer(blob, dtype=np.float32)


def cosine_similarity(a, b) -> float:
    denom = float(np.linalg.norm(a) * np.linalg.norm(b))
    if denom == 0:
        return 0.0
    return float(np.dot(a, b) / denom)


def embed_text(text: str) -> Optional[bytes]:
    """Sync embed → BLOB float32. Returns None if embedder unavailable."""
    embedder = init_embedder()
    if embedder is None or not _HAS_NUMPY:
        return None
    if not text or not str(text).strip():
        return None
    embeddings = list(embedder.embed([str(text)[:8000]]))
    return embedding_to_blob(embeddings[0])


def embed_texts(texts: list[str]) -> list[Optional[bytes]]:
    embedder = init_embedder()
    if embedder is None or not _HAS_NUMPY or not texts:
        return [None] * len(texts)
    cleaned = [str(t)[:8000] if t else "" for t in texts]
    # Preserve empties as None without calling embed on empty batch only
    non_empty_idx = [i for i, t in enumerate(cleaned) if t.strip()]
    result: list[Optional[bytes]] = [None] * len(texts)
    if not non_empty_idx:
        return result
    batch = [cleaned[i] for i in non_empty_idx]
    vectors = list(embedder.embed(batch))
    for j, i in enumerate(non_empty_idx):
        result[i] = embedding_to_blob(vectors[j])
    return result


async def embed_text_async(text: str) -> Optional[bytes]:
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, embed_text, text)


async def embed_texts_async(texts: list[str]) -> list[Optional[bytes]]:
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, embed_texts, texts)
