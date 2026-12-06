"""Testes de deadlines monotônicos, supervisão de tarefas e cancelamento no Fusion (F-06)."""

from __future__ import annotations

import asyncio
import uuid
from unittest.mock import AsyncMock, patch

import aiosqlite
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import database as db_mod
from backend.auth import create_access_token
from backend.fusion.metrics import capture_fusion_metrics
from backend.fusion.orchestrator import executar_fusion
from backend.providers.base import ProviderHTTPError
from backend.ranking.admission import admission_controller
from backend.ranking.health_registry import health_registry
from backend.ranking.token_bucket import token_bucket_manager
from backend.routers import chat as chat_router
from backend.routers import conversations as conv_router


def _build_ws_app() -> FastAPI:
    app = FastAPI()
    app.include_router(chat_router.router)
    app.include_router(conv_router.router)
    return app


async def _seed_f06_db(db_path) -> dict[str, str]:
    await db_mod.init_db()
    conv_id = str(uuid.uuid4())
    user_id = "u-f06"
    async with aiosqlite.connect(db_path) as db:
        await db.execute("UPDATE providers SET enabled = 0")
        await db.execute("UPDATE models SET enabled = 0")
        await db.execute("INSERT OR REPLACE INTO users(id, username, password_hash) VALUES (?, 'f06user', 'h')", (user_id,))
        await db.executemany(
            "INSERT OR REPLACE INTO providers(id, name, base_url, is_free, enabled, api_key) VALUES (?, ?, 'https://example.invalid', 1, 1, 'k')",
            [("p1", "P1"), ("p2", "P2"), ("p3", "P3"), ("p_judge", "PJ")],
        )
        await db.executemany(
            "INSERT OR REPLACE INTO user_api_keys(user_id, provider_id, api_key) VALUES (?, ?, 'k')",
            [(user_id, "p1"), (user_id, "p2"), (user_id, "p3"), (user_id, "p_judge")],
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
        await db.executemany(
            "INSERT OR REPLACE INTO model_rankings(model_id, nexuslocal_score) VALUES (?, ?)",
            [("p1/m1", 80), ("p2/m2", 80), ("p3/m3", 80), ("p_judge/m_judge", 70)],
        )
        await db.execute(
            "INSERT OR REPLACE INTO conversations(id, user_id, title, model_id, provider_id) VALUES (?, ?, 'F06', 'p_judge/m_judge', 'p_judge')",
            (conv_id, user_id),
        )
        await db.execute(
            "INSERT OR REPLACE INTO fusion_config(id, judge_provider_id, judge_model_id, enabled, grounding_enabled) VALUES (1, 'p_judge', 'p_judge/m_judge', 1, 0)"
        )
        await db.execute("DELETE FROM fusion_models")
        await db.execute(
            "INSERT INTO fusion_models(provider_id, model_id, position) VALUES "
            "('p1', 'p1/m1', 0), ('p2', 'p2/m2', 1), ('p3', 'p3/m3', 2)"
        )
        await db.commit()
    return {"user_id": user_id, "conv_id": conv_id}


@pytest.fixture(autouse=True)
def _cleanup():
    token_bucket_manager.reset()
    admission_controller.reset()
    health_registry._records.clear()
    yield
    token_bucket_manager.reset()
    admission_controller.reset()
    health_registry._records.clear()


@pytest.mark.asyncio
async def test_f06_quorum_shadow_telemetry_and_slow_3rd_still_included(tmp_path, monkeypatch):
    """2/3 + falha definitiva fecha rápido; 3º lento dentro do prazo contribui e registra t2/t3 em sombra."""
    db_path = tmp_path / "f06_quorum.db"
    monkeypatch.setattr(db_mod, "DB_PATH", db_path)
    seed = await _seed_f06_db(db_path)

    judge_inputs: list[str] = []

    class Slow3rdProv:
        def __init__(self, pid: str):
            self.pid = pid
            self.api_key = "k"

        async def stream_chat(self, messages, **kwargs):
            if self.pid == "p_judge":
                judge_inputs.append(str(messages))
                yield "Síntese com 3º modelo."
                return
            if self.pid == "p3":
                await asyncio.sleep(0.08)
                yield "Evidência decisiva tardia 99123"
                return
            await asyncio.sleep(0.01)
            yield f"Proposta rápida {self.pid}"

    async def fake_get_provider(pid, conn, user_id=None):
        return Slow3rdProv(pid)

    class NullWS:
        async def send_json(self, payload):
            pass

    with capture_fusion_metrics() as captured, \
         patch("backend.fusion.orchestrator.get_provider", side_effect=fake_get_provider), \
         patch("backend.fusion.orchestrator._precisa_refinar", return_value=False):
        res = await executar_fusion(
            prompt="Teste cauda",
            history=[{"role": "user", "content": "Teste cauda"}],
            websocket=NullWS(),
            conversation_id=seed["conv_id"],
            user_id=seed["user_id"],
            turn_id="t-f06-tail",
        )

    assert res.outcome == "success"
    m = captured[0]
    assert m.t2_quorum_ms is not None
    assert m.t3_panel_done_ms is not None
    assert m.t3_panel_done_ms > m.t2_quorum_ms
    assert m.third_added_value is True
    assert "Evidência decisiva tardia 99123" in judge_inputs[-1]


@pytest.mark.asyncio
async def test_f06_deadline_covers_resolution_but_not_ws_delivery_and_normalizes_prestream_exception(tmp_path, monkeypatch):
    """Prazo reduzido cobre resolução lenta; WS lento não aborta geração; exceção pré-stream é normalizada."""
    db_path = tmp_path / "f06_deadline.db"
    monkeypatch.setattr(db_mod, "DB_PATH", db_path)
    seed = await _seed_f06_db(db_path)

    class NormalProv:
        def __init__(self, pid: str):
            self.pid = pid
            self.api_key = "k"

        async def stream_chat(self, **kwargs):
            yield f"Ok {self.pid}"

    async def delayed_get_provider(pid, conn, user_id=None):
        if pid == "p2":
            # Resolução lenta excede TIMEOUT_MODELO_PARALELO reduzido (0.12s)
            await asyncio.sleep(0.35)
        if pid == "p3":
            # Exceção inesperada pré-stream em 1 posição não derruba os irmãos
            raise RuntimeError("unexpected pre-stream bug")
        return NormalProv(pid)

    class SlowWS:
        def __init__(self):
            self.sent = []

        async def send_json(self, payload):
            await asyncio.sleep(0.015)
            self.sent.append(payload)

    ws = SlowWS()
    with capture_fusion_metrics() as captured, \
         patch("backend.fusion.orchestrator.TIMEOUT_MODELO_PARALELO", 0.12), \
         patch("backend.fusion.orchestrator.get_provider", side_effect=delayed_get_provider), \
         patch("backend.fusion.orchestrator._precisa_refinar", return_value=False):
        res = await executar_fusion(
            prompt="Teste deadline e exceção",
            history=[{"role": "user", "content": "Teste deadline e exceção"}],
            websocket=ws,
            conversation_id=seed["conv_id"],
            user_id=seed["user_id"],
            turn_id="t-f06-dl",
        )

    assert res.outcome == "success"
    p1 = next(p for p in res.positions if p["model_id"] == "p1/m1")
    p2 = next(p for p in res.positions if p["model_id"] == "p2/m2")
    p3 = next(p for p in res.positions if p["model_id"] == "p3/m3")
    assert p1["status"] == "done"
    assert p2["status"] == "error" and p2["error_reason"] == "timeout"
    assert p3["status"] == "error"
    assert captured[0].terminal_count == 1
    assert sum(1 for x in ws.sent if x.get("type") == "stream_end") == 1


@pytest.mark.parametrize("cancel_phase", ["refining", "proposers", "grounding", "judge"])
def test_f06_stop_cancels_child_tasks_and_prevents_new_dispatches_in_every_phase(tmp_path, monkeypatch, cancel_phase):
    """Cancelar durante refino, paralelo, grounding ou síntese encerra os fakes e impede novos despachos."""
    db_path = tmp_path / f"f06_cancel_{cancel_phase}.db"
    monkeypatch.setattr(db_mod, "DB_PATH", db_path)
    seed = asyncio.run(_seed_f06_db(db_path))

    if cancel_phase == "grounding":
        async def _en_g():
            async with aiosqlite.connect(db_path) as db:
                await db.execute("UPDATE fusion_config SET grounding_enabled = 1 WHERE id = 1")
                await db.execute("INSERT OR REPLACE INTO web_search_config(id, enabled, heuristic_enabled) VALUES (1, 1, 0)")
                await db.commit()

        asyncio.run(_en_g())

    dispatched_roles: list[str] = []
    cancelled_fakes = 0

    class CancellableProv:
        def __init__(self, pid: str):
            self.pid = pid
            self.api_key = "k"

        async def stream_chat(self, messages, **kwargs):
            nonlocal cancelled_fakes
            txt = str(messages)
            if "refinador de prompts" in txt:
                role = "refine"
            elif "afirmações factuais VERIFICÁVEIS" in txt:
                role = "claim_detector"
            elif self.pid == "p_judge":
                role = "judge"
            else:
                role = "proposer"
            dispatched_roles.append(role)

            should_hang = (
                (cancel_phase == "refining" and role == "refine")
                or (cancel_phase == "proposers" and role == "proposer")
                or (cancel_phase == "grounding" and role == "claim_detector")
                or (cancel_phase == "judge" and role == "judge")
            )
            if should_hang:
                try:
                    await asyncio.sleep(5.0)
                    yield "nunca"
                except asyncio.CancelledError:
                    cancelled_fakes += 1
                    raise
            if role == "claim_detector":
                yield '["q1"]'
            else:
                yield f"Ok {role}"

    async def fake_get_provider(pid, conn, user_id=None):
        return CancellableProv(pid)

    monkeypatch.setattr("backend.fusion.orchestrator.get_provider", fake_get_provider)
    monkeypatch.setattr("backend.fusion.orchestrator._precisa_refinar", lambda *a, **kw: cancel_phase == "refining")
    monkeypatch.setattr(chat_router, "_resolve_web_search", AsyncMock(return_value=(False, "", [], [], None, [])))
    monkeypatch.setattr("backend.orchestration.pre_router.run_pre_router_triage", AsyncMock(return_value=None))
    monkeypatch.setattr("backend.metrics.task_benchmark_manager.record_task_async", AsyncMock())

    app = _build_ws_app()
    token = create_access_token(seed["user_id"], "f06user", "user")
    req_id = f"req-cancel-{cancel_phase}-{uuid.uuid4().hex[:6]}"
    turn_id = f"turn-cancel-{cancel_phase}"

    with capture_fusion_metrics() as captured, TestClient(app) as client:
        with client.websocket_connect(f"/ws/chat?token={token}") as ws:
            assert ws.receive_json()["type"] == "ready"
            ws.send_json({
                "request_id": req_id,
                "turn_id": turn_id,
                "conversation_id": seed["conv_id"],
                "message": "Teste cancelamento",
                "model_id": "p_judge/m_judge",
                "provider_id": "p_judge",
                "use_memory": False,
                "web_search": False,
                "fusion": True,
            })

            target_seen = False
            for _ in range(30):
                frm = ws.receive_json()
                ftype = frm.get("type")
                if cancel_phase == "refining" and ftype == "fusion_phase" and frm.get("phase") == "refining":
                    target_seen = True
                    break
                if cancel_phase == "proposers" and ftype == "fusion_start":
                    target_seen = True
                    break
                if cancel_phase == "grounding" and ftype == "fusion_grounding" and frm.get("status") == "checking":
                    target_seen = True
                    break
                if cancel_phase == "judge" and ftype == "fusion_judge_start":
                    target_seen = True
                    break
            assert target_seen, f"Fase {cancel_phase} não observada antes do cancelamento"

            import time as _time
            _time.sleep(0.03)
            ws.send_json({"type": "stop_turn", "request_id": req_id, "turn_id": turn_id})
            frames = []
            for _ in range(30):
                frm = ws.receive_json()
                frames.append(frm)
                if frm.get("type") == "stream_end":
                    break
            terminals = [f for f in frames if f.get("type") == "stream_end"]
            assert len(terminals) == 1
            assert terminals[0]["outcome"] == "cancelled"

    assert cancelled_fakes >= 1
    assert captured[0].terminal_outcome == "cancelled"
    if cancel_phase == "refining":
        assert "proposer" not in dispatched_roles and "judge" not in dispatched_roles
    elif cancel_phase == "proposers":
        assert "judge" not in dispatched_roles
    elif cancel_phase == "grounding":
        assert "judge" not in dispatched_roles
