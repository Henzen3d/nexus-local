"""Testes de configuração indivisível e validação em runtime do Fusion (F-02)."""

from __future__ import annotations

import asyncio
import sqlite3
import uuid
from unittest.mock import AsyncMock, patch

import aiosqlite
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from backend import database as db_mod
from backend.auth import create_access_token
from backend.fusion.orchestrator import load_fusion_runtime_snapshot
from backend.routers import chat as chat_router
from backend.routers import conversations as conv_router
from backend.routers.fusion import (
    FusionConfigIn,
    FusionJudgeIn,
    FusionModelIn,
    add_model,
    get_config,
    save_config,
    save_judge,
)


def _build_ws_app() -> FastAPI:
    app = FastAPI()
    app.include_router(chat_router.router)
    app.include_router(conv_router.router)
    return app


async def _seed_config_db(db_path) -> dict[str, str]:
    await db_mod.init_db()
    conv_id = str(uuid.uuid4())
    user_id = "u-f02"
    async with aiosqlite.connect(db_path) as db:
        await db.execute("UPDATE providers SET enabled = 0")
        await db.execute("UPDATE models SET enabled = 0")
        await db.execute("INSERT OR REPLACE INTO users(id, username, password_hash, role) VALUES (?, 'f02user', 'h', 'admin')", (user_id,))
        await db.executemany(
            "INSERT OR REPLACE INTO providers(id, name, base_url, is_free, enabled, api_key) VALUES (?, ?, 'https://example.invalid', 1, 1, 'k')",
            [("p1", "P1"), ("p2", "P2"), ("p3", "P3"), ("p_judge", "PJ")],
        )
        await db.executemany(
            "INSERT OR REPLACE INTO models(id, provider_id, name, display_name, context_length, confirmed_free, enabled) VALUES (?, ?, ?, ?, 131072, 1, 1)",
            [
                ("p1/m1", "p1", "m1", "M1"),
                ("p2/m2", "p2", "m2", "M2"),
                ("p3/m3", "p3", "m3", "M3"),
                ("p_judge/m_judge", "p_judge", "m_judge", "Judge"),
            ],
        )
        await db.execute(
            "INSERT OR REPLACE INTO conversations(id, user_id, title, model_id, provider_id) VALUES (?, ?, 'F02', 'p_judge/m_judge', 'p_judge')",
            (conv_id, user_id),
        )
        await db.execute(
            "INSERT OR REPLACE INTO fusion_config(id, judge_provider_id, judge_model_id, judge_system_prompt, enabled, grounding_enabled) "
            "VALUES (1, 'p_judge', 'p_judge/m_judge', 'Prompt A', 1, 0)"
        )
        await db.execute("DELETE FROM fusion_models")
        await db.execute(
            "INSERT INTO fusion_models(provider_id, model_id, position) VALUES ('p1', 'p1/m1', 0), ('p2', 'p2/m2', 1)"
        )
        await db.commit()
    return {"user_id": user_id, "conv_id": conv_id}


def test_f02_disabled_fusion_makes_zero_external_calls_and_persists_failure_state(tmp_path, monkeypatch):
    """Pedido Fusion com enabled=0 não aciona triagem, busca nem LLM e grava estado consultável."""
    db_path = tmp_path / "f02_disabled.db"
    monkeypatch.setattr(db_mod, "DB_PATH", db_path)
    seed = asyncio.run(_seed_config_db(db_path))

    async def _disable():
        async with aiosqlite.connect(db_path) as db:
            await db.execute("UPDATE fusion_config SET enabled = 0 WHERE id = 1")
            await db.commit()

    asyncio.run(_disable())

    triage_mock = AsyncMock()
    search_mock = AsyncMock()
    provider_mock = AsyncMock()
    monkeypatch.setattr("backend.orchestration.pre_router.run_pre_router_triage", triage_mock)
    monkeypatch.setattr(chat_router, "_resolve_turn_evidence", search_mock)
    monkeypatch.setattr("backend.fusion.orchestrator.get_provider", provider_mock)

    app = _build_ws_app()
    token = create_access_token(seed["user_id"], "f02user", "admin")
    req_id = f"req-dis-{uuid.uuid4().hex[:8]}"

    with TestClient(app) as client:
        with client.websocket_connect(f"/ws/chat?token={token}") as ws:
            assert ws.receive_json()["type"] == "ready"
            ws.send_json({
                "request_id": req_id,
                "turn_id": "turn-dis-1",
                "conversation_id": seed["conv_id"],
                "message": "Oi com fusion desligado",
                "model_id": "p_judge/m_judge",
                "provider_id": "p_judge",
                "use_memory": True,
                "web_search": True,
                "fusion": True,
            })
            frames = []
            for _ in range(10):
                frm = ws.receive_json()
                frames.append(frm)
                if frm["type"] == "stream_end":
                    break

        terminal = [f for f in frames if f["type"] == "stream_end"]
        assert len(terminal) == 1
        assert terminal[0]["outcome"] == "error"
        assert terminal[0]["reason"] == "fusion_disabled"

        status_res = client.get(
            f"/api/conversations/turn-status?request_id={req_id}",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert status_res.status_code == 200
        assert status_res.json()["status"] == "failed"

    assert triage_mock.await_count == 0
    assert search_mock.await_count == 0
    assert provider_mock.await_count == 0


@pytest.mark.asyncio
async def test_f02_atomic_save_config_rolls_back_on_partial_insert_failure(tmp_path, monkeypatch):
    """Falha após atualizar o Juiz e antes da última posição preserva configuração anterior intacta."""
    db_path = tmp_path / "f02_atomic.db"
    monkeypatch.setattr(db_mod, "DB_PATH", db_path)
    await _seed_config_db(db_path)

    real_get_db = db_mod.get_db
    insert_calls = 0

    class FailingSecondInsertConn:
        def __init__(self, inner):
            self._inner = inner

        def execute(self, sql, params=()):
            nonlocal insert_calls
            if "INSERT INTO fusion_models" in sql:
                insert_calls += 1
                if insert_calls == 2:
                    raise sqlite3.OperationalError("simulated disk error on 2nd position")
            return self._inner.execute(sql, params)

        async def commit(self):
            return await self._inner.commit()

        async def rollback(self):
            return await self._inner.rollback()

        async def close(self):
            return await self._inner.close()

        def __getattr__(self, name):
            return getattr(self._inner, name)

    async def failing_get_db():
        return FailingSecondInsertConn(await real_get_db())

    monkeypatch.setattr("backend.routers.fusion.get_db", failing_get_db)

    body = FusionConfigIn(
        judge_provider_id="p3",
        judge_model_id="p3/m3",
        judge_system_prompt="Prompt Novo",
        enabled=True,
        models=[
            FusionModelIn(provider_id="p1", model_id="p1/m1", position=0),
            FusionModelIn(provider_id="p2", model_id="p2/m2", position=1),
            FusionModelIn(provider_id="p_judge", model_id="p_judge/m_judge", position=2),
        ],
    )

    with pytest.raises(sqlite3.OperationalError):
        await save_config(body, current_user={"id": "u-f02", "role": "admin"})

    # Restaura get_db real e confirma que nem o Juiz nem a lista foram alterados
    monkeypatch.setattr("backend.routers.fusion.get_db", real_get_db)
    cfg = await get_config(current_user={"id": "u-f02", "role": "admin"})
    assert cfg["judge_provider_id"] == "p_judge"
    assert cfg["judge_model_id"] == "p_judge/m_judge"
    assert cfg["judge_system_prompt"] == "Prompt A"
    assert [(m["provider_id"], m["model_id"]) for m in cfg["models"]] == [
        ("p1", "p1/m1"),
        ("p2", "p2/m2"),
    ]


@pytest.mark.asyncio
async def test_f02_pair_validation_and_incomplete_prep_vs_execution(tmp_path, monkeypatch):
    """Pares inválidos retornam 422; preparação incompleta é permitida ao salvar mas recusada na execução."""
    db_path = tmp_path / "f02_pairs.db"
    monkeypatch.setattr(db_mod, "DB_PATH", db_path)
    await _seed_config_db(db_path)

    # 1. Par provedor/modelo inválido no save_config -> 422
    with pytest.raises(HTTPException) as exc_bad_judge:
        await save_config(
            FusionConfigIn(judge_provider_id="p1", judge_model_id="p2/m2"),
            current_user={"id": "u-f02", "role": "admin"},
        )
    assert exc_bad_judge.value.status_code == 422

    with pytest.raises(HTTPException) as exc_bad_pos:
        await save_judge(
            FusionJudgeIn(judge_provider_id="p1", judge_model_id="nao/existe"),
            current_user={"id": "u-f02", "role": "admin"},
        )
    assert exc_bad_pos.value.status_code == 422

    with pytest.raises(HTTPException) as exc_bad_add:
        await add_model(
            FusionModelIn(provider_id="p1", model_id="p2/m2", position=0),
            current_user={"id": "u-f02", "role": "admin"},
        )
    assert exc_bad_add.value.status_code == 422

    # 2. Preparar configuração incompleta (enabled=True, sem modelos) salva, mas snapshot recusa execução
    await save_config(
        FusionConfigIn(models=[], enabled=True),
        current_user={"id": "u-f02", "role": "admin"},
    )
    db = await db_mod.get_db()
    try:
        snap = await load_fusion_runtime_snapshot(db)
        assert snap.is_valid is False
        assert snap.error_reason == "fusion_unconfigured"
    finally:
        await db.close()

    # 3. Juiz no mesmo provedor de um proponente é válido na configuração
    res = await save_config(
        FusionConfigIn(
            judge_provider_id="p1",
            judge_model_id="p1/m1",
            enabled=True,
            models=[
                FusionModelIn(provider_id="p1", model_id="p1/m1", position=0),
                FusionModelIn(provider_id="p2", model_id="p2/m2", position=1),
            ],
        ),
        current_user={"id": "u-f02", "role": "admin"},
    )
    assert res["judge_provider_id"] == "p1"
    db = await db_mod.get_db()
    try:
        snap2 = await load_fusion_runtime_snapshot(db)
        assert snap2.is_valid is True
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_f02_concurrent_reads_never_observe_mixed_config(tmp_path, monkeypatch):
    """Leituras concorrentes durante escrita observam integralmente a versão antiga ou a nova."""
    db_path = tmp_path / "f02_conc.db"
    monkeypatch.setattr(db_mod, "DB_PATH", db_path)
    await _seed_config_db(db_path)

    observed: list[tuple[str, tuple[str, ...]]] = []

    async def reader_loop():
        for _ in range(25):
            db = await db_mod.get_db()
            try:
                snap = await load_fusion_runtime_snapshot(db, validate_pairs=False)
                observed.append((snap.judge_model_id, tuple(m["model_id"] for m in snap.models)))
            finally:
                await db.close()
            await asyncio.sleep(0.002)

    async def writer_loop():
        await asyncio.sleep(0.01)
        await save_config(
            FusionConfigIn(
                judge_provider_id="p3",
                judge_model_id="p3/m3",
                models=[
                    FusionModelIn(provider_id="p2", model_id="p2/m2", position=0),
                    FusionModelIn(provider_id="p3", model_id="p3/m3", position=1),
                ],
            ),
            current_user={"id": "u-f02", "role": "admin"},
        )

    await asyncio.gather(reader_loop(), writer_loop())
    valid_states = {
        ("p_judge/m_judge", ("p1/m1", "p2/m2")),
        ("p3/m3", ("p2/m2", "p3/m3")),
    }
    assert all(state in valid_states for state in observed), f"Estado misto observado: {set(observed) - valid_states}"
