"""Testes de instrumentação e linha de base do Modo Fusion (F-01)."""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from unittest.mock import AsyncMock, patch

import aiosqlite
import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import database as db_mod
from backend.auth import create_access_token
from backend.fusion.metrics import (
    FusionTurnMetrics,
    aggregate_metrics,
    capture_fusion_metrics,
    has_visible_public_text,
)
from backend.fusion.orchestrator import executar_fusion
from backend.providers.base import ProviderHTTPError, RateLimitError
from backend.providers.reflection import ReflectionProvider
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


async def _seed_fusion_db(db_path, *, grounding: bool = False) -> dict[str, str]:
    await db_mod.init_db()
    conv_id = str(uuid.uuid4())
    user_id = "u-f01"
    async with aiosqlite.connect(db_path) as db:
        await db.execute("UPDATE providers SET enabled = 0")
        await db.execute("UPDATE models SET enabled = 0")
        await db.execute(
            "INSERT OR REPLACE INTO users(id, username, password_hash) VALUES (?, 'f01user', 'hash')",
            (user_id,),
        )
        await db.executemany(
            "INSERT OR REPLACE INTO providers(id, name, base_url, is_free, enabled, api_key) "
            "VALUES (?, ?, 'https://example.invalid', 1, 1, ?)",
            [
                ("p1", "Prov1", "secret-key-p1"),
                ("p2", "Prov2", "secret-key-p2"),
                ("p3", "Prov3", "secret-key-p3"),
                ("p_res", "ProvRes", "secret-key-res"),
                ("p_judge", "ProvJudge", "secret-key-judge"),
            ],
        )
        await db.executemany(
            "INSERT OR REPLACE INTO user_api_keys(user_id, provider_id, api_key) VALUES (?, ?, ?)",
            [
                (user_id, "p1", "secret-key-p1"),
                (user_id, "p2", "secret-key-p2"),
                (user_id, "p3", "secret-key-p3"),
                (user_id, "p_res", "secret-key-res"),
                (user_id, "p_judge", "secret-key-judge"),
            ],
        )
        await db.executemany(
            "INSERT OR REPLACE INTO models(id, provider_id, name, display_name, context_length, confirmed_free, enabled) "
            "VALUES (?, ?, ?, ?, 131072, 1, 1)",
            [
                ("p1/m1", "p1", "m1", "Model 1"),
                ("p2/m2", "p2", "m2", "Model 2"),
                ("p3/m3", "p3", "m3", "Model 3"),
                ("p_res/m_res", "p_res", "m_res", "Reserve"),
                ("p_judge/m_judge", "p_judge", "m_judge", "Judge"),
            ],
        )
        await db.executemany(
            "INSERT OR REPLACE INTO model_rankings(model_id, nexuslocal_score) VALUES (?, ?)",
            [
                ("p1/m1", 80),
                ("p2/m2", 80),
                ("p3/m3", 80),
                ("p_res/m_res", 95),
                ("p_judge/m_judge", 70),
            ],
        )
        await db.execute(
            "INSERT OR REPLACE INTO conversations(id, user_id, title, model_id, provider_id) "
            "VALUES (?, ?, 'Fusion F01', 'p_judge/m_judge', 'p_judge')",
            (conv_id, user_id),
        )
        await db.execute(
            "INSERT OR REPLACE INTO fusion_config(id, judge_provider_id, judge_model_id, enabled, grounding_enabled) "
            "VALUES (1, 'p_judge', 'p_judge/m_judge', 1, ?)",
            (1 if grounding else 0,),
        )
        await db.execute("DELETE FROM fusion_models")
        await db.execute(
            "INSERT INTO fusion_models(provider_id, model_id, position) VALUES "
            "('p1', 'p1/m1', 0), ('p2', 'p2/m2', 1), ('p3', 'p3/m3', 2)"
        )
        await db.execute(
            "INSERT OR REPLACE INTO web_search_config(id, enabled, heuristic_enabled) VALUES (1, ?, 0)",
            (1 if grounding else 0,),
        )
        await db.commit()
    return {"user_id": user_id, "conv_id": conv_id}


def _reset_runtime_singletons():
    token_bucket_manager.reset()
    admission_controller.reset()
    health_registry._records.clear()


@pytest.mark.asyncio
async def test_f01_metrics_counts_4_and_6_dispatches_and_redacts_logs(tmp_path, monkeypatch, caplog):
    """3/3 sem auxiliares = 4 despachos; com refino e detector = 6; logs sem texto sensível."""
    _reset_runtime_singletons()
    db_path = tmp_path / "f01_counts.db"
    monkeypatch.setattr(db_mod, "DB_PATH", db_path)
    seed = await _seed_fusion_db(db_path, grounding=False)

    dispatch_counts: dict[str, int] = {}

    class ControlledProvider:
        def __init__(self, pid: str):
            self.pid = pid
            self.api_key = f"secret-key-{pid}"

        async def stream_chat(self, model: str, messages: list, **kwargs):
            dispatch_counts[self.pid] = dispatch_counts.get(self.pid, 0) + 1
            prompt_txt = str(messages)
            if "afirmações factuais VERIFICÁVEIS" in prompt_txt:
                yield '["fato secreto para checar"]'
                return
            if "refinador de prompts" in prompt_txt:
                yield "Pergunta secreta refinada sobre isso"
                return
            if self.pid == "p_judge":
                await asyncio.sleep(0.01)
                yield "Resposta consolidada secreta do Juiz."
                return
            yield f"Proposta secreta de {self.pid}\n[CONFIANCA: alta — certo]"

    async def fake_get_provider(pid, conn, user_id=None):
        return ControlledProvider(pid)

    sent: list[dict] = []

    class FakeWS:
        async def send_json(self, payload):
            sent.append(payload)

    # 1) Auxiliares desligados: 3 proposers + 1 judge = 4 despachos
    with caplog.at_level(logging.INFO, logger="nexuslocal.backend.fusion.metrics"), \
         capture_fusion_metrics() as captured, \
         patch("backend.fusion.orchestrator.get_provider", side_effect=fake_get_provider), \
         patch("backend.fusion.orchestrator._precisa_refinar", return_value=False):
        await executar_fusion(
            prompt="Pergunta secreta do usuario",
            history=[{"role": "user", "content": "Pergunta secreta do usuario"}],
            websocket=FakeWS(),
            conversation_id=seed["conv_id"],
            user_id=seed["user_id"],
            force_grounding=False,
            turn_id="turn-f01-4",
        )

    assert len(captured) == 1
    m4 = captured[0]
    assert m4.logical_dispatch_count() == 4
    assert m4.terminal_count == 1
    assert m4.terminal_outcome == "success"
    assert m4.judge_first_public_text_ms is not None
    assert m4.judge_start_ms is not None
    assert m4.judge_first_public_text_ms >= m4.judge_start_ms
    assert sum(1 for x in sent if x.get("type") == "stream_end") == 1

    # Verifica ausência de vazamento em logs
    log_text = "\n".join(r.getMessage() for r in caplog.records)
    for forbidden in ("Pergunta secreta", "Proposta secreta", "Resposta consolidada secreta", "secret-key-", "https://example"):
        assert forbidden not in log_text

    # 2) Auxiliares ligados (refino + detector): 1 refine + 3 proposers + 1 detector + 1 judge = 6 despachos
    caplog.clear()
    sent.clear()
    dispatch_counts.clear()
    async with aiosqlite.connect(db_path) as db:
        await db.execute("UPDATE fusion_config SET grounding_enabled = 1 WHERE id = 1")
        await db.execute("UPDATE web_search_config SET enabled = 1 WHERE id = 1")
        await db.commit()

    with caplog.at_level(logging.INFO, logger="nexuslocal.backend.fusion.metrics"), \
         capture_fusion_metrics() as captured_6, \
         patch("backend.fusion.orchestrator.get_provider", side_effect=fake_get_provider), \
         patch("backend.fusion.orchestrator._precisa_refinar", return_value=True), \
         patch("backend.fusion.orchestrator._buscar_web", return_value=[
             {"title": "Fonte Secreta", "url": "https://segredo.example.com/item", "snippet": "dado"}
         ]):
        await executar_fusion(
            prompt="E quanto a isso?",
            history=[
                {"role": "user", "content": "Contexto previo secreto"},
                {"role": "assistant", "content": "Resposta previa secreta"},
                {"role": "user", "content": "E quanto a isso?"},
            ],
            websocket=FakeWS(),
            conversation_id=seed["conv_id"],
            user_id=seed["user_id"],
            force_grounding=True,
            turn_id="turn-f01-6",
        )

    assert len(captured_6) == 1
    m6 = captured_6[0]
    assert m6.logical_dispatch_count() == 6
    assert m6.grounding_queries_count == 1
    assert m6.grounding_searches_count == 1
    assert m6.terminal_count == 1
    assert m6.judge_first_public_text_ms >= m6.judge_start_ms
    log_text_6 = "\n".join(r.getMessage() for r in caplog.records)
    assert "segredo.example.com" not in log_text_6
    assert "fato secreto" not in log_text_6
    assert "Contexto previo secreto" not in log_text_6


@pytest.mark.asyncio
@pytest.mark.parametrize("valid_count", [2, 1, 0])
async def test_f01_metrics_partial_and_zero_proposals(tmp_path, monkeypatch, valid_count):
    """Cobre 2/3, 1/3 e 0/3 com contagem precisa de taxa de falha parcial."""
    _reset_runtime_singletons()
    db_path = tmp_path / f"f01_{valid_count}.db"
    monkeypatch.setattr(db_mod, "DB_PATH", db_path)
    seed = await _seed_fusion_db(db_path, grounding=False)

    failing = {"p1", "p2", "p3"} - {f"p{i}" for i in range(1, valid_count + 1)}

    class PartialProvider:
        def __init__(self, pid: str):
            self.pid = pid
            self.api_key = f"k-{pid}"

        async def stream_chat(self, **kwargs):
            if self.pid in failing:
                raise ProviderHTTPError(400, f"Invalid request on {self.pid}", provider=self.pid)
            yield f"Resposta de {self.pid}"

    async def fake_get_provider(pid, conn, user_id=None):
        return PartialProvider(pid)

    # Desliga failover neste teste para isolar exatamente 2/3, 1/3 e 0/3 sem colisão com fallback
    async with aiosqlite.connect(db_path) as db:
        await db.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('failover_enabled', 'false')")
        await db.commit()

    class FakeWS:
        async def send_json(self, payload):
            pass

    with capture_fusion_metrics() as captured, \
         patch("backend.fusion.orchestrator.get_provider", side_effect=fake_get_provider), \
         patch("backend.fusion.orchestrator._precisa_refinar", return_value=False):
        await executar_fusion(
            prompt="Teste parcial",
            history=[{"role": "user", "content": "Teste parcial"}],
            websocket=FakeWS(),
            conversation_id=seed["conv_id"],
            user_id=seed["user_id"],
            turn_id=f"turn-{valid_count}",
        )

    m = captured[0]
    assert m.planned_positions == 3
    assert m.valid_positions == valid_count
    assert m.terminal_count == 1
    agg = aggregate_metrics([m])
    if valid_count in (1, 2):
        assert agg["partial_failure_rate"] == 1.0
        assert m.terminal_outcome == "success"
    else:
        assert agg["zero_proposal_rate"] == 1.0
        assert m.terminal_outcome == "empty"
        assert m.terminal_reason == "fusion_no_proposals"
        assert m.judge_first_public_text_ms is None


@pytest.mark.asyncio
async def test_f01_metrics_reasoning_tag_not_counted_as_public_text():
    """Raciocínio (<think>) marca raw chunk, mas NÃO marca primeiro texto público."""
    assert has_visible_public_text("<think>raciocinando") is False
    assert has_visible_public_text("<think>raciocinando</think>  ") is False
    assert has_visible_public_text("<think>raciocinando</think>Resposta") is True

    m = FusionTurnMetrics(
        turn_opaque_id="t-think",
        conversation_opaque_id="c-think",
        accepted_mono=time.perf_counter(),
        fusion_entered_mono=time.perf_counter(),
    )
    m.mark_judge_start("j", "pj")
    acc = "<think>passo 1"
    m.mark_judge_raw_chunk()
    assert not has_visible_public_text(acc)
    assert m.judge_first_raw_chunk_ms is not None
    assert m.judge_first_public_text_ms is None
    acc += "</think>Texto público"
    assert has_visible_public_text(acc)
    m.mark_judge_public_text(delivered=True)
    assert m.judge_first_public_text_ms >= m.judge_first_raw_chunk_ms


def test_f01_ws_detached_client_distinguishes_produced_vs_delivered_and_stop_cancellation(tmp_path, monkeypatch):
    """Via /ws/chat: cliente desanexado produz texto no servidor sem entrega ao vivo, e stop cancela o turno."""
    _reset_runtime_singletons()
    db_path = tmp_path / "f01_ws.db"
    monkeypatch.setattr(db_mod, "DB_PATH", db_path)

    async def _prep():
        return await _seed_fusion_db(db_path, grounding=False)

    seed = asyncio.run(_prep())
    user_id = seed["user_id"]
    conv_id = seed["conv_id"]

    judge_gate = asyncio.Event()
    proposer_gate = asyncio.Event()

    class BarrierProvider:
        def __init__(self, pid: str):
            self.pid = pid
            self.api_key = f"k-{pid}"

        async def stream_chat(self, **kwargs):
            if self.pid == "p_judge":
                await asyncio.sleep(0.18)
                yield "Texto público produzido após desconexão."
                return
            await asyncio.sleep(0.05)
            yield f"Ok {self.pid}"

    async def fake_get_provider(pid, conn, user_id=None):
        return BarrierProvider(pid)

    monkeypatch.setattr("backend.fusion.orchestrator.get_provider", fake_get_provider)
    monkeypatch.setattr("backend.fusion.orchestrator._precisa_refinar", lambda *a, **kw: False)
    monkeypatch.setattr(chat_router, "_resolve_web_search", AsyncMock(return_value=(False, "", [], [], None, [])))
    monkeypatch.setattr("backend.orchestration.pre_router.run_pre_router_triage", AsyncMock(return_value=None))
    monkeypatch.setattr("backend.metrics.task_benchmark_manager.record_task_async", AsyncMock())

    app = _build_ws_app()
    token = create_access_token(user_id, "f01user", "user")

    with capture_fusion_metrics() as captured, TestClient(app) as client:
        # 1) Cliente desconecta após fusion_judge_start (antes do texto público)
        req_det = f"req-det-{uuid.uuid4().hex[:8]}"
        with client.websocket_connect(f"/ws/chat?token={token}") as ws:
            assert ws.receive_json()["type"] == "ready"
            ws.send_json({
                "request_id": req_det,
                "turn_id": "turn-det-1",
                "conversation_id": conv_id,
                "message": "Teste detach fusion",
                "model_id": "p_judge/m_judge",
                "provider_id": "p_judge",
                "use_memory": False,
                "web_search": False,
                "fusion": True,
            })
            seen = []
            for _ in range(30):
                frm = ws.receive_json()
                seen.append(frm["type"])
                if frm["type"] == "fusion_judge_start":
                    break
                if frm["type"] == "stream_end":
                    raise AssertionError(f"stream_end inesperado antes do juiz: {frm} (seen={seen})")
            assert "fusion_judge_start" in seen
        # Aguarda turno terminar em background
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            r = client.get(
                f"/api/conversations/turn-status?request_id={req_det}",
                headers={"Authorization": f"Bearer {token}"},
            )
            if r.json().get("status") == "completed":
                break
            time.sleep(0.03)

    assert len(captured) == 1
    m_det = captured[0]
    assert m_det.judge_first_public_text_ms is not None
    assert m_det.judge_first_delivered_text_ms is None
    assert m_det.client_detached_during_judge is True
    assert m_det.terminal_delivered_ms is None
    assert m_det.server_completed_ms is not None

    # 2) Cancelamento ("Parar") no meio do painel paralelo
    class SlowProposerProvider:
        def __init__(self, pid: str):
            self.pid = pid
            self.api_key = f"k-{pid}"

        async def stream_chat(self, **kwargs):
            await asyncio.sleep(5.0)
            yield "nunca"

    async def fake_slow_provider(pid, conn, user_id=None):
        return SlowProposerProvider(pid)

    monkeypatch.setattr("backend.fusion.orchestrator.get_provider", fake_slow_provider)

    with capture_fusion_metrics() as captured_stop, TestClient(app) as client:
        req_stop = f"req-stop-{uuid.uuid4().hex[:8]}"
        with client.websocket_connect(f"/ws/chat?token={token}") as ws:
            assert ws.receive_json()["type"] == "ready"
            ws.send_json({
                "request_id": req_stop,
                "turn_id": "turn-stop-1",
                "conversation_id": conv_id,
                "message": "Teste parar fusion",
                "model_id": "p_judge/m_judge",
                "provider_id": "p_judge",
                "use_memory": False,
                "web_search": False,
                "fusion": True,
            })
            seen_stop = []
            for _ in range(30):
                frm = ws.receive_json()
                seen_stop.append(frm["type"])
                if frm["type"] == "fusion_start":
                    break
                if frm["type"] == "stream_end":
                    raise AssertionError(f"stream_end inesperado antes do fusion_start: {frm}")
            assert "fusion_start" in seen_stop
            ws.send_json({"type": "stop_turn", "request_id": req_stop, "turn_id": "turn-stop-1"})
            frames = []
            for _ in range(25):
                frm = ws.receive_json()
                frames.append(frm)
                if frm["type"] == "stream_end":
                    break
            terminals = [f for f in frames if f.get("type") == "stream_end"]
            assert len(terminals) == 1
            assert terminals[0]["outcome"] == "cancelled"

    assert len(captured_stop) == 1
    assert captured_stop[0].terminal_outcome == "cancelled"


@pytest.mark.asyncio
async def test_f01_reflection_internal_retry_counts_http_vs_logical_at_transport(tmp_path, monkeypatch):
    """Distingue despacho lógico (1) de tentativas HTTP reais (2) no transporte de ReflectionProvider."""
    _reset_runtime_singletons()
    db_path = tmp_path / "f01_http.db"
    monkeypatch.setattr(db_mod, "DB_PATH", db_path)
    seed = await _seed_fusion_db(db_path, grounding=False)

    http_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal http_calls
        http_calls += 1
        if http_calls == 1:
            return httpx.Response(503, json={"error": {"message": "transient upstream error"}})
        body = (
            'data: {"choices":[{"delta":{"content":"Resposta apos retry interno"}}]}\n\n'
            'data: [DONE]\n\n'
        ).encode("utf-8")
        return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})

    transport = httpx.MockTransport(handler)
    client = httpx.AsyncClient(transport=transport)

    class InstrumentedReflectionProvider(ReflectionProvider):
        def __init__(self, api_key: str):
            super().__init__(api_key=api_key, base_url="https://reflection.test/v1")
            self.last_http_attempts = 0

        def _open_client(self):
            class _Ctx:
                async def __aenter__(self_inner):
                    return client

                async def __aexit__(self_inner, *args):
                    return False

            return _Ctx()

        async def _sleep_before_retry(self, attempt: int, headers):
            await asyncio.sleep(0.001)

        async def stream_chat(self, model: str, messages: list, **kwargs):
            before = http_calls
            try:
                async for tok in super().stream_chat(model, messages, **kwargs):
                    yield tok
            finally:
                self.last_http_attempts = http_calls - before

    refl = InstrumentedReflectionProvider("k-refl")

    class SimpleProv:
        def __init__(self, pid: str):
            self.pid = pid
            self.api_key = f"k-{pid}"

        async def stream_chat(self, **kwargs):
            yield f"Ok {self.pid}"

    async def fake_get_provider(pid, conn, user_id=None):
        if pid == "p1":
            return refl
        return SimpleProv(pid)

    class FakeWS:
        async def send_json(self, payload):
            pass

    try:
        with capture_fusion_metrics() as captured, \
             patch("backend.fusion.orchestrator.get_provider", side_effect=fake_get_provider), \
             patch("backend.fusion.orchestrator._precisa_refinar", return_value=False):
            await executar_fusion(
                prompt="Teste HTTP vs logico",
                history=[{"role": "user", "content": "Teste HTTP vs logico"}],
                websocket=FakeWS(),
                conversation_id=seed["conv_id"],
                user_id=seed["user_id"],
                turn_id="turn-http-1",
            )
    finally:
        await client.aclose()

    m = captured[0]
    assert m.logical_dispatch_count() == 4
    http_total, coverage = m.http_dispatch_count()
    assert http_total == 5  # p1 fez 2 requests HTTP + p2(1) + p3(1) + judge(1)
    assert coverage == "partial_transport"
    p1_attempt = next(a for a in m.attempts if a.role == "proposer" and a.provider_id == "p1")
    assert p1_attempt.http_attempts == 2
    assert p1_attempt.http_count_coverage == "transport_instrumented"
