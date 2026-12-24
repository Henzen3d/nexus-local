"""Testes de conclusão única, resposta parcial, grounding e artefatos do Fusion (F-03)."""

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
from backend.fusion.orchestrator import executar_fusion
from backend.orchestration.turn_runner import turn_runner
from backend.ranking.admission import admission_controller
from backend.ranking.health_registry import health_registry
from backend.ranking.token_bucket import token_bucket_manager
from backend.routers import chat as chat_router
from backend.routers import conversations as conv_router
from backend.routers.conversations import get_conversation


def _build_ws_app() -> FastAPI:
    app = FastAPI()
    app.include_router(chat_router.router)
    app.include_router(conv_router.router)
    return app


async def _seed_f03_db(db_path, *, grounding: bool = True) -> dict[str, str]:
    await db_mod.init_db()
    conv_id = str(uuid.uuid4())
    user_id = "u-f03"
    async with aiosqlite.connect(db_path) as db:
        await db.execute("UPDATE providers SET enabled = 0")
        await db.execute("UPDATE models SET enabled = 0")
        await db.execute("INSERT OR REPLACE INTO users(id, username, password_hash) VALUES (?, 'f03user', 'h')", (user_id,))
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
            [("p1/m1", "p1", "m1", "M1"), ("p2/m2", "p2", "m2", "M2"), ("p_judge/m_judge", "p_judge", "m_judge", "Judge")],
        )
        await db.executemany(
            "INSERT OR REPLACE INTO model_rankings(model_id, nexuslocal_score) VALUES (?, ?)",
            [("p1/m1", 80), ("p2/m2", 80), ("p_judge/m_judge", 70)],
        )
        await db.execute(
            "INSERT OR REPLACE INTO conversations(id, user_id, title, model_id, provider_id) VALUES (?, ?, 'F03', 'p_judge/m_judge', 'p_judge')",
            (conv_id, user_id),
        )
        await db.execute(
            "INSERT OR REPLACE INTO fusion_config(id, judge_provider_id, judge_model_id, enabled, grounding_enabled) VALUES (1, 'p_judge', 'p_judge/m_judge', 1, ?)",
            (1 if grounding else 0,),
        )
        await db.execute("DELETE FROM fusion_models")
        await db.execute(
            "INSERT INTO fusion_models(provider_id, model_id, position) VALUES ('p1', 'p1/m1', 0), ('p2', 'p2/m2', 1)"
        )
        await db.execute("INSERT OR REPLACE INTO web_search_config(id, enabled, heuristic_enabled) VALUES (1, ?, 0)", (1 if grounding else 0,))
        await db.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('failover_enabled', 'false')")
        await db.commit()
    return {"user_id": user_id, "conv_id": conv_id}


@pytest.mark.asyncio
@pytest.mark.parametrize("search_rows", [
    [],
    [{"title": "Fonte Oficial", "url": "https://oficial.example.com/doc", "snippet": "Fato"}],
])
async def test_f03_grounding_preserves_proposer_statuses_and_blocks_proposer_artifacts(tmp_path, monkeypatch, search_rows):
    """Grounding (com 0 ou N links) não sobrescreve posições salvas; fence em proposta não gera artefato."""
    token_bucket_manager.reset()
    admission_controller.reset()
    health_registry._records.clear()
    db_path = tmp_path / f"f03_g_{len(search_rows)}.db"
    monkeypatch.setattr(db_mod, "DB_PATH", db_path)
    seed = await _seed_f03_db(db_path, grounding=True)

    user_msg_id = str(uuid.uuid4())
    asst_msg_id = str(uuid.uuid4())
    async with aiosqlite.connect(db_path) as db:
        await db.execute(
            "INSERT INTO messages(id, conversation_id, role, content) VALUES (?, ?, 'user', 'Crie um HTML')",
            (user_msg_id, seed["conv_id"]),
        )
        await db.commit()

    html_fence_proposer = "```html\n<!DOCTYPE html><html><body><h1>Proposta</h1></body></html>\n```"
    html_fence_judge = "Aqui está:\n```html\n<!DOCTYPE html><html><body><h1>Juiz Final</h1></body></html>\n```"

    class Prov:
        def __init__(self, pid: str):
            self.pid = pid
            self.api_key = "k"

        async def stream_chat(self, **kwargs):
            if "afirmações factuais VERIFICÁVEIS" in str(kwargs.get("messages", "")):
                yield '["consulta factual"]'
                return
            if self.pid == "p_judge":
                yield html_fence_judge
                return
            yield html_fence_proposer

    async def fake_get_provider(pid, conn, user_id=None):
        return Prov(pid)

    sent = []

    class FakeWS:
        async def send_json(self, payload):
            sent.append(payload)

    with patch("backend.fusion.orchestrator.get_provider", side_effect=fake_get_provider), \
         patch("backend.fusion.orchestrator._precisa_refinar", return_value=False), \
         patch("backend.fusion.orchestrator._buscar_web", return_value=search_rows):
        res = await executar_fusion(
            prompt="Crie um HTML",
            history=[{"role": "user", "content": "Crie um HTML"}],
            websocket=FakeWS(),
            conversation_id=seed["conv_id"],
            user_id=seed["user_id"],
            force_grounding=True,
            user_msg_id=user_msg_id,
            assistant_message_id=asst_msg_id,
            turn_id="turn-f03-g",
        )

    assert res.outcome == "success"
    assert len(res.positions) == 2
    assert len(res.artifacts) == 1  # Somente a síntese completa do Juiz gera artefato!

    detail = await get_conversation(seed["conv_id"], current_user={"id": seed["user_id"], "role": "user"})
    fusion_cards = [m for m in detail["messages"] if m["role"] == "fusion_status"]
    assert len(fusion_cards) == 1
    statuses = fusion_cards[0]["fusion_statuses"]
    assert len(statuses) == 2
    assert [s["model_id"] for s in statuses] == ["p1/m1", "p2/m2"]
    assert all(s["status"] == "done" and s["duration_ms"] is not None for s in statuses)

    asst = [m for m in detail["messages"] if m["role"] == "assistant"][0]
    if search_rows:
        assert asst["web_search_used"] is True
        assert asst["web_search_sources"][0]["url"] == "https://oficial.example.com/doc"
    else:
        assert not asst["web_search_used"]

    # Apenas 1 artefato salvo no banco (do Juiz, nunca das propostas)
    async with aiosqlite.connect(db_path) as db:
        async with db.execute("SELECT msg_id, content FROM artifacts WHERE conv_id = ?", (seed["conv_id"],)) as cur:
            art_rows = await cur.fetchall()
    assert len(art_rows) == 1
    assert art_rows[0][0] == asst_msg_id
    assert "Juiz Final" in art_rows[0][1]


@pytest.mark.asyncio
async def test_f03_empty_and_reasoning_only_proposers_and_judge_fail_cleanly(tmp_path, monkeypatch):
    """Proposta só de raciocínio/marcador e Juiz vazio não são promovidos a sucesso."""
    token_bucket_manager.reset()
    admission_controller.reset()
    db_path = tmp_path / "f03_empty.db"
    monkeypatch.setattr(db_mod, "DB_PATH", db_path)
    seed = await _seed_f03_db(db_path, grounding=False)

    # 1. Todos proposers vazios/só-raciocínio -> fusion_no_proposals
    class EmptyPropProv:
        def __init__(self, pid: str):
            self.pid = pid
            self.api_key = "k"

        async def stream_chat(self, **kwargs):
            if self.pid == "p1":
                yield "<think>pensando muito</think>  "
            elif self.pid == "p2":
                yield "[CONFIANCA: alta — sem texto]"
            else:
                yield "   "

    async def fake_get_empty(pid, conn, user_id=None):
        return EmptyPropProv(pid)

    class NullWS:
        async def send_json(self, payload):
            pass

    with patch("backend.fusion.orchestrator.get_provider", side_effect=fake_get_empty), \
         patch("backend.fusion.orchestrator._precisa_refinar", return_value=False):
        res1 = await executar_fusion(
            prompt="Teste vazio",
            history=[{"role": "user", "content": "Teste vazio"}],
            websocket=NullWS(),
            conversation_id=seed["conv_id"],
            user_id=seed["user_id"],
            turn_id="t-empty-prop",
        )
    assert res1.outcome == "empty"
    assert res1.reason == "fusion_no_proposals"
    assert all(p["status"] == "error" for p in res1.positions)

    # 2. Proposers OK, Juiz retorna apenas raciocínio/vazio -> judge_empty, zero mensagens, zero artefatos
    class EmptyJudgeProv:
        def __init__(self, pid: str):
            self.pid = pid
            self.api_key = "k"

        async def stream_chat(self, **kwargs):
            if self.pid == "p_judge":
                yield "<think>apenas raciocinio</think>"
            else:
                yield "Proposta válida"

    async def fake_get_ej(pid, conn, user_id=None):
        return EmptyJudgeProv(pid)

    with patch("backend.fusion.orchestrator.get_provider", side_effect=fake_get_ej), \
         patch("backend.fusion.orchestrator._precisa_refinar", return_value=False):
        res2 = await executar_fusion(
            prompt="Teste juiz vazio",
            history=[{"role": "user", "content": "Teste juiz vazio"}],
            websocket=NullWS(),
            conversation_id=seed["conv_id"],
            user_id=seed["user_id"],
            turn_id="t-empty-judge",
        )
    assert res2.outcome == "empty"
    assert res2.reason == "judge_empty"

    async with aiosqlite.connect(db_path) as db:
        async with db.execute("SELECT COUNT(*) FROM messages WHERE conversation_id = ?", (seed["conv_id"],)) as cur:
            assert (await cur.fetchone())[0] == 0
        async with db.execute("SELECT COUNT(*) FROM artifacts WHERE conv_id = ?", (seed["conv_id"],)) as cur:
            assert (await cur.fetchone())[0] == 0


def test_f03_ws_partial_timeout_zero_artifacts_and_idempotent_resend(tmp_path, monkeypatch):
    """Timeout parcial preserva parcial sem artefatos e não promove reenvio a already_completed; sucesso é idempotente."""
    token_bucket_manager.reset()
    admission_controller.reset()
    db_path = tmp_path / "f03_ws.db"
    monkeypatch.setattr(db_mod, "DB_PATH", db_path)
    seed = asyncio.run(_seed_f03_db(db_path, grounding=False))

    class TimeoutJudgeProv:
        def __init__(self, pid: str):
            self.pid = pid
            self.api_key = "k"

        async def stream_chat(self, **kwargs):
            if self.pid == "p_judge":
                yield "```html\n<!DOCTYPE html><html><body>Parcial"
                await asyncio.sleep(5.0)
            else:
                yield "Proposta completa"

    async def fake_get_timeout(pid, conn, user_id=None):
        return TimeoutJudgeProv(pid)

    monkeypatch.setattr("backend.fusion.orchestrator.get_provider", fake_get_timeout)
    monkeypatch.setattr("backend.fusion.orchestrator._precisa_refinar", lambda *a, **kw: False)
    monkeypatch.setattr("backend.fusion.orchestrator.TIMEOUT_JUIZ", 0.08)
    monkeypatch.setattr(chat_router, "_resolve_web_search", AsyncMock(return_value=(False, "", [], [], None, [])))
    monkeypatch.setattr("backend.orchestration.pre_router.run_pre_router_triage", AsyncMock(return_value=None))
    monkeypatch.setattr("backend.metrics.task_benchmark_manager.record_task_async", AsyncMock())

    app = _build_ws_app()
    token = create_access_token(seed["user_id"], "f03user", "user")
    req_partial = f"req-part-{uuid.uuid4().hex[:8]}"

    with TestClient(app) as client:
        with client.websocket_connect(f"/ws/chat?token={token}") as ws:
            assert ws.receive_json()["type"] == "ready"
            ws.send_json({
                "request_id": req_partial,
                "turn_id": "turn-part-1",
                "conversation_id": seed["conv_id"],
                "message": "Gere um HTML parcial",
                "model_id": "p_judge/m_judge",
                "provider_id": "p_judge",
                "use_memory": False,
                "web_search": False,
                "fusion": True,
            })
            frames = []
            for _ in range(30):
                frm = ws.receive_json()
                frames.append(frm)
                if frm["type"] == "stream_end":
                    break
            term = [f for f in frames if f["type"] == "stream_end"][0]
            assert term["outcome"] == "timeout"
            assert term["reason"] == "judge_partial_timeout"

        # Zero artefatos salvos para o parcial, e estado do pedido é 'timeout' com Juiz real
        status_res = client.get(
            f"/api/conversations/turn-status?request_id={req_partial}",
            headers={"Authorization": f"Bearer {token}"},
        ).json()
        assert status_res["status"] == "timeout"
        assert status_res["model_id"] == "p_judge/m_judge"

        async def _check_partial_db():
            async with aiosqlite.connect(db_path) as db:
                async with db.execute("SELECT COUNT(*) FROM artifacts WHERE conv_id = ?", (seed["conv_id"],)) as cur:
                    assert (await cur.fetchone())[0] == 0
                async with db.execute("SELECT turn_status FROM messages WHERE id = ?", (status_res["assistant_message_id"],)) as cur:
                    assert (await cur.fetchone())[0] == "partial"

        asyncio.run(_check_partial_db())

        # Sucesso completo com outro request_id e reenvio idempotente do mesmo request_id
        calls_ok = 0

        class OkProv:
            def __init__(self, pid: str):
                self.pid = pid
                self.api_key = "k"

            async def stream_chat(self, **kwargs):
                nonlocal calls_ok
                calls_ok += 1
                if self.pid == "p_judge":
                    yield "```html\n<!DOCTYPE html><html><body><h1>Completo</h1></body></html>\n```"
                else:
                    yield "Proposta"

        async def fake_get_ok(pid, conn, user_id=None):
            return OkProv(pid)

        monkeypatch.setattr("backend.fusion.orchestrator.get_provider", fake_get_ok)
        monkeypatch.setattr("backend.fusion.orchestrator.TIMEOUT_JUIZ", 10.0)

        req_ok = f"req-ok-{uuid.uuid4().hex[:8]}"
        with client.websocket_connect(f"/ws/chat?token={token}") as ws:
            assert ws.receive_json()["type"] == "ready"
            payload_ok = {
                "request_id": req_ok,
                "turn_id": "turn-ok-1",
                "conversation_id": seed["conv_id"],
                "message": "Gere um HTML completo",
                "model_id": "p_judge/m_judge",
                "provider_id": "p_judge",
                "use_memory": False,
                "web_search": False,
                "fusion": True,
            }
            ws.send_json(payload_ok)
            for _ in range(30):
                if ws.receive_json()["type"] == "stream_end":
                    break
            assert calls_ok == 3

            # Reenvio com o mesmo request_id -> already_completed, ZERO novas chamadas!
            import time as _time
            _time.sleep(0.05)
            ws.send_json({**payload_ok, "turn_id": "turn-ok-dup"})
            dup_frames = []
            for _ in range(10):
                f = ws.receive_json()
                dup_frames.append(f)
                if f["type"] == "stream_end":
                    break
            assert dup_frames[-1]["outcome"] == "success"
            assert dup_frames[-1]["finish_reason"] == "already_completed"
            assert calls_ok == 3

            # Parar após commit -> retorna completed sem apagar/duplicar
            stop_after = client.post(
                "/api/conversations/turn-stop",
                json={"request_id": req_ok},
                headers={"Authorization": f"Bearer {token}"},
            ).json()
            assert stop_after["status"] == "completed"
