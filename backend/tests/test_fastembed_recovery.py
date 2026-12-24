"""P-012. Modelo falso, relógio controlado, sem rede nem arquivos de produção."""
import asyncio
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from backend.projects import embedder as e


@pytest.fixture
def model(monkeypatch, tmp_path):
    clock = [100.]
    for key, value in dict(_EMBEDDER=None, _EMBEDDER_INIT=False, _EMBEDDER_LOADING=False,
                           _EMBEDDER_ERROR=None, _retry_at=0., _failures=0,
                           time=SimpleNamespace(monotonic=lambda: clock[0])).items():
        monkeypatch.setattr(e, key, value)
    (tmp_path / "models").mkdir()
    monkeypatch.setenv("FASTEMBED_CACHE_PATH", str(tmp_path / "models"))
    instance = Mock()
    instance.embed.return_value = [[0.2, 0.8]]
    factory = Mock(return_value=instance)
    monkeypatch.setitem(sys.modules, "fastembed", SimpleNamespace(TextEmbedding=factory))
    return factory, instance, clock


def test_retry_after_rate_limit_is_background_only(model):
    factory, instance, clock = model
    factory.side_effect = [RuntimeError("429 private marker"), instance]
    assert not e.warm_up_embedder()
    assert e.embedder_state() == "retrying"
    assert "private marker" not in e.get_embedder_error()
    clock[0] += 59
    assert not e.warm_up_embedder()
    clock[0] += 1
    assert e.embed_text("chat") is None
    assert e.embed_texts(["project"]) == [None]
    assert factory.call_count == 1
    assert e.warm_up_embedder()
    assert e.get_embedder_error() is None and e.embedder_state() == "ready"
    assert e.embed_text("chat") and e.embed_texts(["project"])[0]
    assert factory.call_count == 2 and e._failures == 0


@pytest.mark.asyncio
async def test_automatic_backoff_capped_and_recovers_without_traffic(model, monkeypatch):
    factory, instance, clock = model
    factory.side_effect = [RuntimeError()] * 5 + [instance]
    delays = []

    async def sleep(seconds):
        delays.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr(e, "asyncio", SimpleNamespace(sleep=sleep, to_thread=asyncio.to_thread))
    assert await e.recover_embedder()
    assert delays == [60, 300, 900, 3600, 3600]
    assert factory.call_count == 6


@pytest.mark.asyncio
async def test_cancel_retry_during_backoff(model, monkeypatch):
    factory, _, _ = model
    factory.side_effect = ValueError()
    waiting = asyncio.Event()

    async def sleep(_):
        waiting.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(e, "asyncio", SimpleNamespace(sleep=sleep, to_thread=asyncio.to_thread))
    task = asyncio.create_task(e.recover_embedder())
    await asyncio.wait_for(waiting.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert factory.call_count == 1


def test_concurrent_consumers_do_not_wait_or_duplicate_load(model):
    factory, instance, _ = model
    entered, release = Event(), Event()

    def load(**kwargs):
        entered.set()
        assert release.wait(5)
        return instance

    factory.side_effect = load
    with ThreadPoolExecutor(max_workers=2) as pool:
        loading = pool.submit(e.warm_up_embedder)
        try:
            assert entered.wait(5)
            assert e.embedder_state() == "loading"
            assert pool.submit(e.embed_text, "query").result(timeout=2) is None
            assert not e.warm_up_embedder()
        finally:
            release.set()
        assert loading.result(timeout=5)
    assert factory.call_count == 1


def test_absent_dependency_does_not_retry(model):
    factory, _, clock = model
    factory.side_effect = ImportError()
    assert not e.warm_up_embedder()
    clock[0] += 7200
    assert not e.warm_up_embedder()
    assert e.embedder_state() == "missing" and factory.call_count == 1


def test_model_not_published_until_valid_embedding(model):
    factory, instance, clock = model
    instance.embed.return_value = [[float("nan")]]
    assert not e.warm_up_embedder() and not e.is_embedder_ready()
    instance.embed.return_value = [[1., 0.]]
    clock[0] += 60
    assert e.warm_up_embedder() and factory.call_count == 2


def test_existing_cache_preferred_after_recreation(model, tmp_path):
    factory, _, _ = model
    (tmp_path / "models" / "fixture").write_text("synthetic")
    assert e.warm_up_embedder()
    factory.assert_called_once_with(model_name=e.DEFAULT_MODEL, local_files_only=True)


def test_partial_cache_falls_back_to_standard_loader(model, tmp_path):
    factory, instance, _ = model
    (tmp_path / "models" / "partial").touch()
    factory.side_effect = [ValueError(), instance]
    assert e.warm_up_embedder()
    assert factory.call_args_list[0].kwargs["local_files_only"]
    assert factory.call_args_list[1].kwargs == {"model_name": e.DEFAULT_MODEL}


@pytest.mark.asyncio
async def test_admin_stats_retry_then_ready_without_triggering_download(model, monkeypatch, tmp_path):
    import sqlite3
    from contextlib import closing
    from backend.cache import manager

    db = tmp_path / "stats.db"
    with closing(sqlite3.connect(db)) as conn:
        for table in ("cache_exact", "cache_semantic"):
            conn.execute(f"CREATE TABLE {table}(hits INTEGER, token_est INTEGER)")
    monkeypatch.setattr(manager, "DB_PATH", db)
    factory, instance, clock = model
    factory.side_effect = [ValueError("private marker"), instance]
    assert not e.warm_up_embedder()
    clock[0] += 60
    stats = (await manager.cache_manager.stats())["semantic"]
    assert stats["embedder_state"] == "retrying" and not stats["embedder_ready"]
    assert "private marker" not in stats["embedder_error"] and factory.call_count == 1
    assert e.warm_up_embedder()
    stats = (await manager.cache_manager.stats())["semantic"]
    assert stats["embedder_state"] == "ready" and stats["embedder_ready"]
    assert stats["embedder_error"] is None
