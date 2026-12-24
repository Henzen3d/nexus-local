"""Testes de snapshot/reattach do Fusion no TurnDeliveryAdapter e reconstrução no GET /api/conversations/{id} (F-07)."""

from __future__ import annotations

import asyncio
import json
import uuid
from unittest.mock import AsyncMock, patch

import aiosqlite
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import database as db_mod
from backend.auth import create_access_token
from backend.orchestration.turn_runner import TurnDeliveryAdapter, turn_runner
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


class _FakeSocket:
    def __init__(self) -> None:
        self.frames: list[dict] = []

    async def send_json(self, data: dict) -> None:
        self.frames.append(data)


@pytest.mark.asyncio
async def test_turn_delivery_adapter_replays_fusion_snapshot_before_stream_start_and_tokens():
    ws1 = _FakeSocket()
    adapter = TurnDeliveryAdapter(ws=ws1, turn_id="turn-1", conversation_id="conv-1")

    await adapter.send_json({
        "type": "request_ack",
        "conversation_id": "conv-1",
        "user_message_id": "u-1",
        "status": "streaming",
    })
    await adapter.send_json({"type": "fusion_start", "models": ["p1/m1", "p2/m2"]})
    await adapter.send_json({"type": "fusion_refined_prompt", "prompt": "Refined question"})
    await adapter.send_json({
        "type": "fusion_status",
        "position": 1,
        "model_id": "p2/m2",
        "provider_id": "p2",
        "status": "error",
        "error_reason": "timeout",
        "attempt": 2,
        "duration_ms": 1500,
    })
    await adapter.send_json({
        "type": "fusion_status",
        "position": 0,
        "model_id": "p1/m1_alt",
        "resolved_model_id": "p1/m1_alt",
        "original_model_id": "p1/m1",
        "was_fallback": True,
        "provider_id": "p1",
        "status": "done",
        "response": "Resposta P1",
        "confidence": "alta",
        "attempt": 2,
        "duration_ms": 820,
    })
    await adapter.send_json({"type": "fusion_grounding", "status": "done", "queries": ["q1"], "found": True})
    await adapter.send_json({"type": "fusion_phase", "phase": "judge"})
    await adapter.send_json({"type": "fusion_judge_start", "model_id": "pj/judge", "provider_id": "pj"})
    await adapter.send_json({"type": "stream_start", "conversation_id": "conv-1", "from_cache": False})
    await adapter.send_json({"type": "token", "content": "Parte 1 "})

    adapter.detach(ws1)

    ws2 = _FakeSocket()
    await adapter.attach(ws2, turn_id="turn-2")

    types = [f["type"] for f in ws2.frames]
    assert types == [
        "request_ack",
        "fusion_start",
        "fusion_refined_prompt",
        "fusion_status",
        "fusion_status",
        "fusion_grounding",
        "fusion_phase",
        "fusion_judge_start",
        "stream_start",
        "token",
    ]
    # Ordered by position (0 before 1)
    assert ws2.frames[3]["position"] == 0
    assert ws2.frames[3]["was_fallback"] is True
    assert ws2.frames[3]["resolved_model_id"] == "p1/m1_alt"
    assert ws2.frames[4]["position"] == 1
    assert ws2.frames[4]["error_reason"] == "timeout"
    assert ws2.frames[-1]["content"] == "Parte 1 "
    assert all(f["turn_id"] == "turn-2" for f in ws2.frames)


@pytest.mark.asyncio
async def test_turn_delivery_adapter_fusion_snapshot_is_bounded():
    adapter = TurnDeliveryAdapter(turn_id="turn-bound", conversation_id="conv-bound")
    await adapter.send_json({"type": "fusion_start", "models": [f"m{i}" for i in range(50)]})
    assert len(adapter.fusion_models) == 32
    for i in range(45):
        await adapter.send_json({
            "type": "fusion_status",
            "position": i,
            "model_id": f"m{i}",
            "status": "done",
        })
    assert len(adapter.fusion_statuses) == 32


async def _seed_reattach_db(db_path) -> dict[str, str]:
    await db_mod.init_db()
    conv_id = str(uuid.uuid4())
    user_id = "u-f07"
    async with aiosqlite.connect(db_path) as db:
        await db.execute("UPDATE providers SET enabled = 0")
        await db.execute("UPDATE models SET enabled = 0")
        await db.execute("INSERT OR REPLACE INTO users(id, username, password_hash) VALUES (?, 'f07user', 'h')", (user_id,))
        await db.executemany(
            "INSERT OR REPLACE INTO providers(id, name, base_url, is_free, enabled, api_key) VALUES (?, ?, 'https://example.invalid', 1, 1, 'k')",
            [("p1", "P1"), ("p2", "P2"), ("p_judge", "PJ")],
        )
        await db.executemany(
            "INSERT OR REPLACE INTO user_api_keys(user_id, provider_id, api_key) VALUES (?, ?, 'k')",
            [(user_id, "p1"), (user_id, "p2"), (user_id, "p_judge")],
        )
        await db.executemany(
            "INSERT OR REPLACE INTO models(id, provider_id, name, display_name, context_length, confirmed_free, enabled) VALUES (?, ?, ?, ?, 131072, 1, 1)",
            [
                ("p1/m1", "p1", "m1", "M1"),
                ("p1/m1_alt", "p1", "m1_alt", "M1 Alt"),
                ("p2/m2", "p2", "m2", "M2"),
                ("p_judge/m_judge", "p_judge", "m_judge", "Judge"),
            ],
        )
        await db.executemany(
            "INSERT OR REPLACE INTO model_rankings(model_id, nexuslocal_score) VALUES (?, ?)",
            [("p1/m1", 80), ("p1/m1_alt", 78), ("p2/m2", 80), ("p_judge/m_judge", 70)],
        )
        await db.execute(
            "INSERT OR REPLACE INTO conversations(id, user_id, title, model_id, provider_id) VALUES (?, ?, 'F07', 'p_judge/m_judge', 'p_judge')",
            (conv_id, user_id),
        )
        await db.execute(
            "INSERT OR REPLACE INTO fusion_config(id, judge_provider_id, judge_model_id, enabled, grounding_enabled) VALUES (1, 'p_judge', 'p_judge/m_judge', 1, 0)"
        )
        await db.execute("DELETE FROM fusion_models")
        await db.execute(
            "INSERT INTO fusion_models(provider_id, model_id, position) VALUES ('p1', 'p1/m1', 0), ('p2', 'p2/m2', 1)"
        )
        await db.execute("INSERT OR REPLACE INTO web_search_config(id, enabled, heuristic_enabled) VALUES (1, 0, 0)")
        await db.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('failover_enabled', 'true')")
        await db.commit()
    return {"user_id": user_id, "conv_id": conv_id}


@pytest.mark.asyncio
async def test_f07_live_disconnect_reattach_and_reload_with_fallback(tmp_path, monkeypatch):
    token_bucket_manager.reset()
    admission_controller.reset()
    health_registry._records.clear()
    db_path = tmp_path / "f07_reattach.db"
    monkeypatch.setattr(db_mod, "DB_PATH", db_path)
    seed = await _seed_reattach_db(db_path)

    p2_gate = asyncio.Event()

    class _MockProvider:
        def __init__(self, pid: str) -> None:
            self.pid = pid

        async def stream_chat(self, model: str, **_kwargs):
            if model == "m1":
                raise RuntimeError("429 rate limit")
            if model == "m1_alt":
                yield "Proposta alternativa P1 [CONFIANCA: ALTA | motivo: ok]"
                return
            if model == "m2":
                await p2_gate.wait()
                yield "Proposta P2 [CONFIANCA: MEDIA | motivo: ok]"
                return
            if model == "m_judge":
                yield "Síntese final do Juiz."
                return
            yield "ok"

    async def _fake_get_provider(pid, *_args, **_kwargs):
        return _MockProvider(pid)

    async def _fake_get_model_name(mid, *_args, **_kwargs):
        return mid.split("/", 1)[-1]

    async def _fake_candidates(_conn, model_id, provider_id, *_args, **_kwargs):
        if model_id == "p1/m1":
            return [("p1/m1", "p1", False), ("p1/m1_alt", "p1", True)]
        return [(model_id, provider_id, False)]

    app = _build_ws_app()
    token = create_access_token(seed["user_id"], "f07user", "user")
    req_id = f"req-f07-{uuid.uuid4().hex[:8]}"

    with (
        patch("backend.fusion.orchestrator.get_provider", side_effect=_fake_get_provider),
        patch("backend.fusion.orchestrator.get_model_name", side_effect=_fake_get_model_name),
        patch("backend.fusion.orchestrator._precisa_refinar", return_value=False),
    ):
        with TestClient(app) as client:
            with client.websocket_connect(f"/ws/chat?token={token}") as ws1:
                assert ws1.receive_json()["type"] == "ready"
                ws1.send_json({
                    "request_id": req_id,
                    "turn_id": "turn-ws1",
                    "conversation_id": seed["conv_id"],
                    "message": "Explique arquitetura resiliente",
                    "model_id": "p_judge/m_judge",
                    "provider_id": "p_judge",
                    "fusion": True,
                    "use_memory": False,
                    "web_search": False,
                })
                seen_ws1 = []
                for _ in range(15):
                    f = ws1.receive_json()
                    seen_ws1.append(f)
                    if f.get("type") == "fusion_status" and f.get("status") == "done":
                        break
                assert any(f.get("type") == "fusion_start" for f in seen_ws1)

            # WS1 disconnected mid-parallel while p2 is still blocked on p2_gate.
            with client.websocket_connect(f"/ws/chat?token={token}") as ws2:
                assert ws2.receive_json()["type"] == "ready"
                ws2.send_json({
                    "request_id": req_id,
                    "turn_id": "turn-ws2",
                    "conversation_id": seed["conv_id"],
                    "message": "Explique arquitetura resiliente",
                    "model_id": "p_judge/m_judge",
                    "provider_id": "p_judge",
                    "fusion": True,
                    "use_memory": False,
                    "web_search": False,
                })
                # Let p2 finish now that ws2 is attached
                p2_gate.set()
                frames_ws2 = []
                for _ in range(40):
                    f = ws2.receive_json()
                    frames_ws2.append(f)
                    if f.get("type") == "stream_end":
                        break

                types_ws2 = [f.get("type") for f in frames_ws2]
                assert "fusion_start" in types_ws2
                assert "stream_end" in types_ws2
                assert frames_ws2[-1]["outcome"] == "success"
                # Judge text delivered once
                judge_tokens = "".join(f.get("content", "") for f in frames_ws2 if f.get("type") == "token")
                assert judge_tokens == "Síntese final do Juiz."

            resp = client.get(
                f"/api/conversations/{seed['conv_id']}",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert resp.status_code == 200
            msgs = resp.json()["messages"]
            fusion_msgs = [m for m in msgs if m["role"] == "fusion_status"]
            assert len(fusion_msgs) == 1
            fmsg = fusion_msgs[0]
            assert fmsg["fusion_judge_model_id"] == "p_judge/m_judge"
            assert fmsg["fusion_judge_provider_id"] == "p_judge"
            assert fmsg["fusion_is_partial"] is False
            statuses = fmsg["fusion_statuses"]
            assert len(statuses) == 2
            pos0 = next(s for s in statuses if s["position"] == 0)
            assert pos0["was_fallback"] is True
            assert pos0["original_model_id"] == "p1/m1"
            assert pos0["resolved_model_id"] == "p1/m1_alt"
            assert pos0["attempt"] >= 1
            assert isinstance(pos0["duration_ms"], (int, float))


@pytest.mark.asyncio
async def test_f07_get_conversation_tolerates_legacy_fusion_metadata(tmp_path, monkeypatch):
    db_path = tmp_path / "f07_legacy.db"
    monkeypatch.setattr(db_mod, "DB_PATH", db_path)
    seed = await _seed_reattach_db(db_path)

    legacy_meta = json.dumps({
        "statuses": [
            {"model_id": "p1/m1", "status": "done", "response": "ok"},
            {"model_id": "p2/m2", "status": "error"},
        ],
        "judge_model_id": "p_judge/m_judge",
    })
    async with aiosqlite.connect(db_path) as db:
        await db.execute(
            "INSERT INTO messages(id, conversation_id, role, content, model_id, fusion_metadata, created_at) VALUES (?, ?, 'assistant', 'Resposta', 'p_judge/m_judge', ?, '2026-01-01T00:00:00Z')",
            ("msg-legacy-1", seed["conv_id"], legacy_meta),
        )
        await db.commit()

    app = _build_ws_app()
    token = create_access_token(seed["user_id"], "f07user", "user")
    with TestClient(app) as client:
        resp = client.get(
            f"/api/conversations/{seed['conv_id']}",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 200
        msgs = resp.json()["messages"]
        fusion_msgs = [m for m in msgs if m["role"] == "fusion_status"]
        assert len(fusion_msgs) == 1
        fmsg = fusion_msgs[0]
        assert fmsg["fusion_judge_model_id"] == "p_judge/m_judge"
        assert fmsg["fusion_judge_provider_id"] is None
        assert fmsg["fusion_is_partial"] is False
        assert len(fmsg["fusion_statuses"]) == 2
        assert fmsg["fusion_statuses"][0]["position"] == 0
        assert fmsg["fusion_statuses"][1]["provider_id"] == ""
        assert fmsg["fusion_statuses"][1]["was_fallback"] is False
