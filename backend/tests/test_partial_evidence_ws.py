"""Evidência parcial/ausente no turno (meta-harness etapa 02, item 3) via WS real.

Com provedores/busca/ferramentas falsos e SQLite descartável (conftest):
- clima responde + busca complementar de alerta oficial vazia/falha →
  o contexto do modelo traz a previsão confirmada e declara o alerta
  sem confirmação (parcial);
- busca solicitada (mode=on) sobre fato atual volta vazia → o contexto
  declara a evidência ausente após a busca (absent);
- controle com cobertura completa: contexto e cache como antes, sem avisos;
- ``off``: zero chamadas web e nenhum aviso que apresente a busca como
  executada; ferramenta independente segue intacta;
- fingerprint ``evidence:partial|absent`` segrega o cache semântico e
  ``cache_response=False`` impede leitura/escrita nesses turnos.

Nenhuma chamada extra é feita para classificar cobertura: os estados vêm
dos desfechos já observados pelo fluxo (contadores de chamadas conferidos).
"""

import asyncio
import time
import uuid
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import database as dbmod
from backend.auth import create_access_token
from backend.orchestration.pre_router import IntentRouting
from backend.routers import chat as chat_router
from backend.tools.base import ToolResult


# ── unidade pura: estados já observados → cobertura ───────────────────────────

def test_evidence_coverage_state_from_observed_outcomes():
    from backend.orchestration.turn_policy import evidence_coverage_state

    # Busca bloqueada (off) ou não tentada nunca é "faltante".
    assert evidence_coverage_state(
        web_outcomes=[{"role": "primary", "attempted": False, "outcome": "blocked_client_off"}],
        has_tool_results=True,
    )["state"] == "complete"
    assert evidence_coverage_state()["state"] == "complete"

    # Complemento vazio com ferramenta presente → parcial (com o papel).
    partial = evidence_coverage_state(
        web_outcomes=[{"role": "complement", "attempted": True, "outcome": "empty"}],
        has_tool_results=True,
    )
    assert partial["state"] == "partial"
    assert partial["web_missing"] is True
    assert partial["web_missing_roles"] == ["complement"]

    # Busca tentada sem nada utilizável → ausente.
    absent = evidence_coverage_state(
        web_outcomes=[{"role": "primary", "attempted": True, "outcome": "timeout"}],
    )
    assert absent["state"] == "absent" and absent["web_missing"] is True

    # Sucesso com evidência presente → completo, sem faltantes.
    assert evidence_coverage_state(
        web_outcomes=[{"role": "primary", "attempted": True, "outcome": "success"}],
        web_used=True,
    ) == {
        "state": "complete", "web_missing": False, "web_missing_roles": [],
        "web_not_executed": False, "web_not_executed_roles": [], "tool_failed": False,
    }

    # Busca complementar prevista, não executada por prazo (attempted=false):
    # parcial com ferramenta confirmada, sem virar web_missing (nada afirma
    # busca executada). Bloqueios off/servidor nunca entram nesse caminho.
    planned = evidence_coverage_state(
        web_outcomes=[{"role": "complement", "attempted": False, "outcome": "not_started_timeout"}],
        has_tool_results=True,
    )
    assert planned["state"] == "partial"
    assert planned["web_missing"] is False
    assert planned["web_not_executed"] is True
    assert planned["web_not_executed_roles"] == ["complement"]
    for blocked in ("blocked_client_off", "blocked_web_disabled"):
        assert evidence_coverage_state(
            web_outcomes=[{"role": "complement", "attempted": False, "outcome": blocked}],
            has_tool_results=True,
        )["state"] == "complete"


# ── infra WS com fakes (captura o contexto efetivamente enviado) ─────────────

@pytest.fixture
async def ws_env(monkeypatch):
    await dbmod.init_db()
    chat_router._user_sockets.clear()
    user_id = f"pev-{uuid.uuid4().hex[:8]}"
    db = await dbmod.get_db()
    try:
        await db.execute(
            "INSERT INTO users (id, username, password_hash, role) VALUES (?, ?, 'x', 'user')",
            (user_id, user_id),
        )
        await db.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES ('tool_auto_detection', 'true')"
        )
        await db.commit()
    finally:
        await db.close()

    calls = {"provider": 0, "web": 0, "tool": 0, "triage": 0, "config": 0, "tools_global": 0}
    state = {
        "triage_needs_web": True,
        "server_enabled": True,
        "tool_success": False,
        "web_empty": False,
        "web_raises": False,
        "web_discarded_only": False,
        "web_mixed_valid": False,
        "tool_sleep_s": 0.0,
        "provider_sleep_s": 0.0,
        "expire_clock_after_tool": False,
        "config_sleep_s": 0.0,
        "config_calls_at_expiry": None,
        "tools_global_sleep_s": 0.0,
        "config_durations_s": [],
        "tools_global_durations_s": [],
    }
    captured: list[dict] = []

    async def fake_resolve_and_stream(ws, db_, conversation_id, uid, model_id, provider_id, history, *args, **kwargs):
        calls["provider"] += 1
        captured.append({
            "history": history,
            "system": history[0].get("content", "") if history else "",
            "fingerprint": args[0] if args else None,
            "cache_response": kwargs.get("cache_response", True),
        })
        await ws.send_json({"type": "stream_start", "conversation_id": conversation_id})
        if state.get("provider_sleep_s"):
            await asyncio.sleep(state["provider_sleep_s"])
        await ws.send_json({"type": "token", "content": "Resposta sintética do fake."})
        return "Resposta sintética do fake.", None, model_id, provider_id

    async def fake_triage(*args, **kwargs):
        calls["triage"] += 1
        return IntentRouting(
            intent_tier="specific_lookup",
            reasoning_effort="medium",
            needs_web_search=state["triage_needs_web"],
            search_queries=["eleição Vila Esperança resultado"] if state["triage_needs_web"] else [],
            strict_constraints=[],
            mode_status_pt="",
            triage_source="heuristic_rules",
            latency_ms=0.0,
        )

    async def fake_get_web_search_config(db_):
        calls["config"] = calls.get("config", 0) + 1
        _t0 = time.monotonic()
        try:
            if state.get("config_sleep_s"):
                await asyncio.sleep(state["config_sleep_s"])
            return {
                "enabled": state["server_enabled"],
                "heuristic_enabled": True,
                "heuristic_sensitivity": "medium",
            }
        finally:
            state["config_durations_s"].append(time.monotonic() - _t0)

    async def fake_is_tools_globally_enabled(db_):
        calls["tools_global"] = calls.get("tools_global", 0) + 1
        _t0 = time.monotonic()
        try:
            if state.get("tools_global_sleep_s"):
                await asyncio.sleep(state["tools_global_sleep_s"])
            return True
        finally:
            state["tools_global_durations_s"].append(time.monotonic() - _t0)

    async def fake_web(*args, **kwargs):
        calls["web"] += 1
        if state["web_raises"]:
            raise RuntimeError("falha sintética da busca")
        if state["web_empty"]:
            return {"search_results": [], "scraped_pages": [], "executed_queries": ["q"], "metrics": {"results_returned": 0}}
        if state.get("web_discarded_only"):
            # Busca executou e retornou itens, mas TODOS são descartados pela
            # lista canônica (localhost, IP privado, credencial na URL).
            return {
                "search_results": [
                    {"url": "http://localhost:8000/admin", "title": "Local descartado", "snippet": "segredo local descartado"},
                    {"url": "http://127.0.0.1:9000/interno", "title": "IP privado descartado", "snippet": "segredo ip descartado"},
                    {"url": "https://user:pass@example.org/cred", "title": "Credencial descartada", "snippet": "segredo credencial descartado"},
                ],
                "scraped_pages": [{
                    "url": "http://10.0.0.5/x", "title": "Página privada descartada",
                    "text_sample": "segredo página descartada", "articles": [], "tables": [],
                }],
                "executed_queries": ["eleição Vila Esperança resultado"],
                "metrics": {"results_returned": 4},
            }
        if state.get("web_mixed_valid"):
            return {
                "search_results": [
                    {"url": "http://localhost:8000/admin", "title": "Local descartado", "snippet": "segredo local descartado"},
                    {"url": "https://example.org/fonte", "title": "Fonte sintética", "snippet": "Evidência sintética."},
                ],
                "scraped_pages": [],
                "executed_queries": ["eleição Vila Esperança resultado"],
                "metrics": {"results_returned": 2},
            }
        return {
            "search_results": [{
                "url": "https://example.org/fonte", "title": "Fonte sintética",
                "snippet": "Evidência sintética.",
            }],
            "scraped_pages": [],
            "executed_queries": ["eleição Vila Esperança resultado"],
            "metrics": {"results_returned": 1},
        }

    async def fake_dispatch(family, params, **kwargs):
        calls["tool"] += 1
        if state.get("tool_sleep_s"):
            await asyncio.sleep(state["tool_sleep_s"])
        if state["tool_success"] and family == "weather":
            if state.get("expire_clock_after_tool"):
                # Relógio controlado: após entregar a previsão, o prazo de
                # evidência já venceu para a próxima fase (busca complementar).
                _clock = getattr(chat_router, "time", None)
                if _clock is not None and hasattr(_clock, "offset"):
                    _clock.offset += 30.0
                state["config_calls_at_expiry"] = calls.get("config", 0)
            return ToolResult(
                success=True, family=family, provider_id="fake-weather",
                data={"forecast": "chuva à tarde em Vila Esperança"},
            )
        return ToolResult(success=False, family=family, provider_id="fake", data={}, error="no_data")

    monkeypatch.setattr(chat_router, "resolve_and_stream", fake_resolve_and_stream)
    monkeypatch.setattr("backend.orchestration.pre_router.run_pre_router_triage", fake_triage)
    monkeypatch.setattr(chat_router, "get_web_search_config", fake_get_web_search_config)
    monkeypatch.setattr(chat_router, "execute_agentic_search", fake_web)
    monkeypatch.setattr("backend.tools.dispatcher.dispatch_tool", fake_dispatch)
    monkeypatch.setattr(
        "backend.tools.dispatcher.is_tools_globally_enabled", fake_is_tools_globally_enabled,
    )
    monkeypatch.setattr(chat_router, "run_post_turn_indexing", AsyncMock(), raising=False)

    yield {"user_id": user_id, "calls": calls, "state": state, "captured": captured}
    chat_router._user_sockets.clear()


def _wait_no_aiosqlite_threads(timeout=10.0):
    """Aguarda as conexões aiosqlite do turno fecharem antes de encerrar o TestClient.

    Só considera threads que ainda mantêm conexão aberta (``_conn`` válido):
    threads órfãs de outros módulos de teste (loop já fechado, sem conexão)
    não pertencem a este turno e não devem invalidar a asserção.
    """
    import threading
    import time

    import aiosqlite.core as aio_core

    def _holds_open_connection(thread) -> bool:
        try:
            return getattr(thread, "_conn", None) is not None
        except ValueError:  # aiosqlite: "no active connection"
            return False

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        alive = [
            t for t in threading.enumerate()
            if isinstance(t, aio_core.Connection) and t.is_alive()
            and _holds_open_connection(t)
        ]
        if not alive:
            return
        time.sleep(0.02)
    raise AssertionError("threads aiosqlite não encerradas antes de fechar o TestClient")


def _collect_until_terminal(ws, limit=120):
    frames = []
    for _ in range(limit):
        frame = ws.receive_json()
        frames.append(frame)
        if frame.get("type") == "stream_end":
            break
    return frames


def _payload(prompt, **extra):
    payload = {
        "request_id": f"pev-req-{uuid.uuid4().hex[:10]}",
        "turn_id": f"pev-turn-{uuid.uuid4().hex[:10]}",
        "conversation_id": None,
        "message": prompt,
        "model_id": "fake/model",
        "provider_id": "fake",
        "use_memory": False,
        "fusion": False,
    }
    payload.update(extra)
    return payload


def _run_ws(env, payload):
    token = create_access_token(env["user_id"], env["user_id"], "user")
    app = FastAPI()
    app.include_router(chat_router.router)
    with TestClient(app) as client:
        with client.websocket_connect(f"/ws/chat?token={token}") as ws:
            assert ws.receive_json() == {"type": "ready"}
            ws.send_json(payload)
            frames = _collect_until_terminal(ws)
        _wait_no_aiosqlite_threads()
    terminals = [f for f in frames if f.get("type") == "stream_end"]
    assert len(terminals) == 1 and terminals[0].get("outcome") == "success", frames
    assert env["captured"], "provedor falso não foi chamado"
    cap = env["captured"][-1]
    cap["frames"] = frames
    cap["terminal"] = terminals[0]
    return cap


ELECTION_Q = "Qual foi o resultado da eleição municipal de Vila Esperança?"
WEATHER_ALERT_Q = "Qual a previsão do tempo em Vila Esperança amanhã e há algum alerta oficial?"


# ── cenário A: ferramenta responde, complemento web vazio/falha → parcial ────

def test_partial_weather_ok_official_alert_search_empty(ws_env):
    ws_env["state"]["tool_success"] = True
    ws_env["state"]["triage_needs_web"] = False
    ws_env["state"]["web_empty"] = True
    cap = _run_ws(ws_env, _payload(WEATHER_ALERT_Q, web_search_mode="auto"))
    assert ws_env["calls"]["tool"] == 1
    assert ws_env["calls"]["web"] == 1  # uma única busca complementar, sem reclassificação
    assert ws_env["calls"]["provider"] == 1
    system = cap["system"]
    assert "chuva à tarde em Vila Esperança" in system  # previsão confirmada presente
    assert "EVIDÊNCIA PARCIAL VERIFICADA" in system
    assert "sem confirmação" in system  # alerta oficial sinalizado como não confirmado
    assert "PESQUISA NA WEB (PRECEDÊNCIA" not in system
    assert "evidence:partial" in (cap["fingerprint"] or "")
    assert cap["cache_response"] is False  # nunca reaproveita/grava como turno completo


def test_partial_weather_ok_official_alert_search_fails(ws_env):
    ws_env["state"]["tool_success"] = True
    ws_env["state"]["triage_needs_web"] = False
    ws_env["state"]["web_raises"] = True
    cap = _run_ws(ws_env, _payload(WEATHER_ALERT_Q, web_search_mode="auto"))
    assert ws_env["calls"]["tool"] == 1
    assert ws_env["calls"]["web"] == 1
    assert "chuva à tarde em Vila Esperança" in cap["system"]
    assert "EVIDÊNCIA PARCIAL VERIFICADA" in cap["system"]
    assert "evidence:partial" in (cap["fingerprint"] or "")


# ── cenário B: busca solicitada vazia → ausente ───────────────────────────────

def test_absent_requested_search_empty_declares_limitation(ws_env):
    ws_env["state"]["triage_needs_web"] = False
    ws_env["state"]["web_empty"] = True
    cap = _run_ws(ws_env, _payload(
        ELECTION_Q, web_search_mode="on", web_search=True,
    ))
    assert ws_env["calls"]["web"] == 1
    assert ws_env["calls"]["tool"] == 0
    assert ws_env["calls"]["provider"] == 1
    system = cap["system"]
    assert "EVIDÊNCIA AUSENTE APÓS BUSCA" in system
    assert "não retornou fontes utilizáveis" in system
    assert "<dados_web>" not in system
    assert "PESQUISA NA WEB (PRECEDÊNCIA" not in system
    assert "evidence:absent" in (cap["fingerprint"] or "")
    assert cap["cache_response"] is False


# ── correção 1: busca com TODAS as fontes descartadas pela lista canônica ────

DISCARDED_MARKERS = (
    "localhost:8000/admin",
    "127.0.0.1:9000/interno",
    "user:pass@example.org",
    "10.0.0.5/x",
    "segredo local descartado",
    "segredo ip descartado",
    "segredo credencial descartado",
    "segredo página descartada",
    "Local descartado",
    "IP privado descartado",
    "Credencial descartada",
    "Página privada descartada",
)


def _assert_no_discarded_leak(cap):
    history_text = "\n".join(
        str(m.get("content") or "") for m in cap.get("history") or []
    )
    for marker in DISCARDED_MARKERS:
        assert marker not in cap["system"], marker
        assert marker not in history_text, marker
    # Nenhuma fonte exibida no stream_end nem bloco de pesquisa ao modelo.
    assert cap["terminal"].get("web_search_sources") == []
    assert cap["terminal"].get("web_search_used") is False
    assert "<dados_web>" not in cap["system"]
    assert "PESQUISA NA WEB (PRECEDÊNCIA" not in cap["system"]


def test_absent_when_all_search_sources_discarded_by_canonical_list(ws_env):
    ws_env["state"]["triage_needs_web"] = False
    ws_env["state"]["web_discarded_only"] = True
    cap = _run_ws(ws_env, _payload(
        ELECTION_Q, web_search_mode="on", web_search=True,
    ))
    assert ws_env["calls"]["web"] == 1  # tentativa registrada/executada
    assert ws_env["calls"]["tool"] == 0
    assert ws_env["calls"]["provider"] == 1
    assert "EVIDÊNCIA AUSENTE APÓS BUSCA" in cap["system"]
    assert "não retornou fontes utilizáveis" in cap["system"]
    _assert_no_discarded_leak(cap)
    assert "evidence:absent" in (cap["fingerprint"] or "")
    assert cap["cache_response"] is False  # cache normal ignorado nos dois sentidos


def test_partial_when_tool_ok_but_all_web_sources_discarded(ws_env):
    ws_env["state"]["tool_success"] = True
    ws_env["state"]["triage_needs_web"] = False
    ws_env["state"]["web_discarded_only"] = True
    cap = _run_ws(ws_env, _payload(WEATHER_ALERT_Q, web_search_mode="auto"))
    assert ws_env["calls"]["tool"] == 1
    assert ws_env["calls"]["web"] == 1
    assert ws_env["calls"]["provider"] == 1
    assert "chuva à tarde em Vila Esperança" in cap["system"]  # ferramenta útil presente
    assert "EVIDÊNCIA PARCIAL VERIFICADA" in cap["system"]
    assert "sem confirmação" in cap["system"]
    _assert_no_discarded_leak(cap)
    assert "evidence:partial" in (cap["fingerprint"] or "")
    assert cap["cache_response"] is False


def test_mixed_discarded_and_valid_source_stays_complete_control(ws_env):
    ws_env["state"]["triage_needs_web"] = False
    ws_env["state"]["web_mixed_valid"] = True
    cap = _run_ws(ws_env, _payload(
        ELECTION_Q, web_search_mode="on", web_search=True,
    ))
    assert ws_env["calls"]["web"] == 1
    assert "EVIDÊNCIA PARCIAL" not in cap["system"]
    assert "EVIDÊNCIA AUSENTE" not in cap["system"]
    # Só a fonte válida é exibida; as descartadas não vazam nem como texto.
    assert [s.get("url") for s in cap["terminal"].get("web_search_sources") or []] == [
        "https://example.org/fonte"
    ]
    assert cap["terminal"].get("web_search_used") is True
    history_text = "\n".join(str(m.get("content") or "") for m in cap.get("history") or [])
    assert "Fonte sintética" in history_text
    for marker in DISCARDED_MARKERS:
        assert marker not in history_text, marker
    assert "evidence:" not in (cap["fingerprint"] or "")
    assert cap["cache_response"] is True


# ── controle: cobertura completa preservada ──────────────────────────────────

def test_complete_control_web_success_no_partial_notice(ws_env):
    ws_env["state"]["triage_needs_web"] = False
    cap = _run_ws(ws_env, _payload(
        ELECTION_Q, web_search_mode="on", web_search=True,
    ))
    assert ws_env["calls"]["web"] == 1
    system = cap["system"]
    assert "EVIDÊNCIA PARCIAL" not in system
    assert "EVIDÊNCIA AUSENTE" not in system
    # A evidência web segue no histórico do usuário, como antes.
    user_texts = [
        m.get("content") for m in cap["history"] if m.get("role") == "user"
    ]
    assert any(isinstance(t, str) and "<dados_web>" in t and "Fonte sintética" in t for t in user_texts)
    fp = cap["fingerprint"] or ""
    assert "web-citations:v2:" in fp
    assert "evidence:" not in fp
    assert cap["cache_response"] is True


# ── cenário C: off respeita o bloqueio e não narra busca executada ───────────

def test_off_zero_web_calls_and_no_search_claim(ws_env):
    ws_env["state"]["triage_needs_web"] = True  # triagem recomendaria busca
    cap = _run_ws(ws_env, _payload(
        ELECTION_Q, web_search_mode="off", web_search=True,
    ))
    assert ws_env["calls"]["web"] == 0
    assert ws_env["calls"]["provider"] == 1
    system = cap["system"]
    assert "PESQUISA NA WEB (PRECEDÊNCIA" not in system
    assert "EVIDÊNCIA PARCIAL" not in system
    assert "EVIDÊNCIA AUSENTE" not in system
    assert "evidence:" not in (cap["fingerprint"] or "")


def test_off_independent_weather_tool_without_web_notice(ws_env):
    ws_env["state"]["tool_success"] = True
    ws_env["state"]["triage_needs_web"] = False
    cap = _run_ws(ws_env, _payload(
        "Qual a previsão do tempo em Vila Esperança amanhã?", web_search_mode="off",
    ))
    assert ws_env["calls"]["tool"] == 1
    assert ws_env["calls"]["web"] == 0
    system = cap["system"]
    assert "chuva à tarde em Vila Esperança" in system
    assert "EVIDÊNCIA PARCIAL" not in system  # web não tentada não vira "parcial"
    assert "evidence:" not in (cap["fingerprint"] or "")


# ── cache: fingerprint ausente difere do turno simples ───────────────────────

def test_absent_fingerprint_segregated_from_plain_turn(ws_env):
    ws_env["state"]["triage_needs_web"] = False
    plain = _run_ws(ws_env, _payload("Conte sobre Vila Esperança", web_search_mode="auto"))
    assert ws_env["calls"]["web"] == 0
    assert "evidence:" not in (plain["fingerprint"] or "")

    ws_env["state"]["web_empty"] = True
    absent = _run_ws(ws_env, _payload(ELECTION_Q, web_search_mode="on"))
    fp_absent = absent["fingerprint"] or ""
    assert "evidence:absent" in fp_absent
    assert absent["fingerprint"] != plain["fingerprint"]


# ── item 5: prazo monotônico de evidência propagado aos fallbacks ────────────

def test_tool_expires_before_web_fallback_search_not_started(ws_env, monkeypatch):
    # Ferramenta lenta consome o orçamento de evidência (0,6s) e expira;
    # o fallback web NÃO pode iniciar chamada nova com mínimo artificial.
    monkeypatch.setattr(chat_router, "EVIDENCE_BUDGET_SECONDS", 0.6)
    ws_env["state"]["tool_success"] = True
    ws_env["state"]["tool_sleep_s"] = 3.0
    ws_env["state"]["triage_needs_web"] = False
    cap = _run_ws(ws_env, _payload(WEATHER_ALERT_Q, web_search_mode="auto"))
    assert ws_env["calls"]["tool"] == 1
    assert ws_env["calls"]["web"] == 0  # fallback não iniciado após expirar
    assert ws_env["calls"]["provider"] == 1  # geração segue, sem evidência
    # Sem afirmar busca executada: só a limitação genérica de ferramenta.
    assert "EVIDÊNCIA AUSENTE APÓS BUSCA" not in cap["system"]
    assert "informe a limitação" in cap["system"]
    assert "evidence:absent" in (cap["fingerprint"] or "")
    assert cap["cache_response"] is False
    assert cap["terminal"].get("web_search_sources") == []


def test_web_fallback_runs_when_tool_fails_within_deadline(ws_env, monkeypatch):
    # Controle: ferramenta falha rápido, dentro do prazo → fallback web cabe
    # no orçamento e executa exatamente uma vez.
    monkeypatch.setattr(chat_router, "EVIDENCE_BUDGET_SECONDS", 5.0)
    ws_env["state"]["tool_success"] = False
    ws_env["state"]["triage_needs_web"] = False
    cap = _run_ws(ws_env, _payload(WEATHER_ALERT_Q, web_search_mode="auto"))
    assert ws_env["calls"]["tool"] == 1
    assert ws_env["calls"]["web"] == 1
    assert ws_env["calls"]["provider"] == 1
    sources = cap["terminal"].get("web_search_sources") or []
    assert sources and sources[0]["url"] == "https://example.org/fonte"
    assert "EVIDÊNCIA PARCIAL VERIFICADA" not in cap["system"]
    # Ferramenta falhou, web respondeu: cobertura parcial pela ferramenta,
    # sem aviso de busca faltante — cache segue segregado.
    assert "evidence:partial" in (cap["fingerprint"] or "")
    assert cap["cache_response"] is False


def test_disconnect_during_turn_reconnect_status_single_completion(ws_env):
    # Reconexão: cliente cai durante a geração (após ferramenta+busca);
    # turn-status reconcilia um único terminal completed e o efeito da
    # ferramenta já gravado permanece, sem nova chamada ao reconectar.
    from backend.routers import conversations as conv_router

    ws_env["state"]["tool_success"] = True
    ws_env["state"]["triage_needs_web"] = False
    ws_env["state"]["provider_sleep_s"] = 0.8
    token = create_access_token(ws_env["user_id"], ws_env["user_id"], "user")
    payload = _payload(WEATHER_ALERT_Q, web_search_mode="auto")
    app = FastAPI()
    app.include_router(chat_router.router)
    app.include_router(conv_router.router)
    headers = {"Authorization": f"Bearer {token}"}
    with TestClient(app) as client:
        with client.websocket_connect(f"/ws/chat?token={token}") as ws:
            assert ws.receive_json() == {"type": "ready"}
            ws.send_json(payload)
            seen = []
            for _ in range(30):
                frame = ws.receive_json()
                seen.append(frame.get("type"))
                if frame.get("type") == "stream_start":
                    break
            assert "stream_start" in seen
        # Desconectado: consulta/reconexão pelo request_id durável.
        status = None
        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline:
            r = client.get(
                f"/api/conversations/turn-status?request_id={payload['request_id']}",
                headers=headers,
            )
            status = r.json()
            if status.get("status") == "completed":
                break
            time.sleep(0.05)
        assert status is not None and status["status"] == "completed", status
        conv_id = status["conversation_id"]
        conv = client.get(f"/api/conversations/{conv_id}", headers=headers).json()
        assistants = [m for m in conv["messages"] if m["role"] == "assistant"]
        assert len(assistants) == 1  # exatamente um turno/terminal persistido
        assert assistants[0]["content"] == "Resposta sintética do fake."
        steps = assistants[0].get("process_steps") or []
        assert any(
            s.get("id") == "tool-weather" and s.get("status") == "completed"
            for s in steps
        ), steps
        assert conv["pending_turn"] is None
    _wait_no_aiosqlite_threads()
    assert ws_env["calls"]["tool"] == 1
    assert ws_env["calls"]["web"] == 1
    assert ws_env["calls"]["provider"] == 1


# ── regressão item 5: complementar prevista, prazo vencido após a ferramenta ─

def _offset_clock(monkeypatch):
    import time as time_mod

    class _OffsetClock:
        def __init__(self):
            self.offset = 0.0

        def monotonic(self):
            return time_mod.monotonic() + self.offset

        def __getattr__(self, name):
            return getattr(time_mod, name)

    clock = _OffsetClock()
    monkeypatch.setattr(chat_router, "time", clock)
    return clock


def test_complement_expired_after_tool_partial_alert_unconfirmed(ws_env, monkeypatch):
    # Ferramenta entrega a previsão; o relógio controlado vence o prazo antes
    # da busca complementar: zero web, parcial, alerta sem confirmação — sem
    # alegar que a busca foi executada.
    _offset_clock(monkeypatch)
    ws_env["state"]["tool_success"] = True
    ws_env["state"]["triage_needs_web"] = False
    ws_env["state"]["expire_clock_after_tool"] = True
    cap = _run_ws(ws_env, _payload(WEATHER_ALERT_Q, web_search_mode="auto"))
    assert ws_env["calls"]["tool"] == 1
    assert ws_env["calls"]["web"] == 0
    assert ws_env["calls"]["provider"] == 1
    system = cap["system"]
    assert "chuva à tarde em Vila Esperança" in system  # previsão preservada
    assert "não foi executada" in system
    assert "sem confirmação" in system
    assert "busca web executada neste turno" not in system
    assert "EVIDÊNCIA PARCIAL VERIFICADA" not in system
    assert "evidence:partial" in (cap["fingerprint"] or "")
    assert cap["cache_response"] is False
    assert cap["terminal"].get("web_search_sources") == []


def test_complement_expired_off_preserved_no_partial(ws_env, monkeypatch):
    # off + prazo vencido: segue bloqueio do cliente, nunca parcial por prazo.
    _offset_clock(monkeypatch)
    ws_env["state"]["tool_success"] = True
    ws_env["state"]["triage_needs_web"] = False
    ws_env["state"]["expire_clock_after_tool"] = True
    cap = _run_ws(ws_env, _payload(WEATHER_ALERT_Q, web_search_mode="off"))
    assert ws_env["calls"]["tool"] == 1
    assert ws_env["calls"]["web"] == 0
    assert ws_env["calls"]["provider"] == 1
    assert "chuva à tarde em Vila Esperança" in cap["system"]
    assert "BUSCA NÃO EXECUTADA POR PRAZO" not in cap["system"]
    assert "evidence:" not in (cap["fingerprint"] or "")


def test_complement_expired_server_disabled_preserved(ws_env, monkeypatch):
    # Servidor desabilitado + prazo vencido: bloqueio do servidor preservado.
    _offset_clock(monkeypatch)
    ws_env["state"]["tool_success"] = True
    ws_env["state"]["triage_needs_web"] = False
    ws_env["state"]["server_enabled"] = False
    ws_env["state"]["expire_clock_after_tool"] = True
    cap = _run_ws(ws_env, _payload(WEATHER_ALERT_Q, web_search_mode="auto"))
    assert ws_env["calls"]["tool"] == 1
    assert ws_env["calls"]["web"] == 0
    assert ws_env["calls"]["provider"] == 1
    assert "chuva à tarde em Vila Esperança" in cap["system"]
    assert "BUSCA NÃO EXECUTADA POR PRAZO" not in cap["system"]
    assert "evidence:" not in (cap["fingerprint"] or "")
    # Nem a leitura de configuração começa depois do prazo: o snapshot no
    # instante da expiração (dentro da ferramenta) não muda até o fim.
    assert ws_env["state"]["config_calls_at_expiry"] is not None
    assert ws_env["calls"]["config"] == ws_env["state"]["config_calls_at_expiry"]


def test_complement_expired_slow_config_no_read_after_deadline(ws_env, monkeypatch):
    # Configuração lenta (1,5s na leitura memoizada do início): a previsão
    # chega, o prazo vence antes da complementar e NENHUMA leitura de
    # configuração/agente/search_start começa depois disso.
    _offset_clock(monkeypatch)
    ws_env["state"]["tool_success"] = True
    ws_env["state"]["triage_needs_web"] = False
    ws_env["state"]["expire_clock_after_tool"] = True
    ws_env["state"]["config_sleep_s"] = 1.5
    cap = _run_ws(ws_env, _payload(WEATHER_ALERT_Q, web_search_mode="auto"))
    assert ws_env["calls"]["tool"] == 1
    assert ws_env["calls"]["web"] == 0
    assert ws_env["calls"]["provider"] == 1
    # Gate lido antes do prazo (memoizado), zero leituras novas depois dele.
    assert ws_env["state"]["config_calls_at_expiry"] >= 1
    assert ws_env["calls"]["config"] == ws_env["state"]["config_calls_at_expiry"]
    frames = cap["frames"]
    assert not [f for f in frames if f.get("type") == "search_start"]
    terminals = [f for f in frames if f.get("type") == "stream_end"]
    assert len(terminals) == 1 and terminals[0].get("outcome") == "success"
    system = cap["system"]
    assert "chuva à tarde em Vila Esperança" in system
    assert "não foi executada" in system and "sem confirmação" in system
    assert "evidence:partial" in (cap["fingerprint"] or "")
    assert cap["cache_response"] is False
    assert cap["terminal"].get("web_search_sources") == []


# ── item 5: leituras de configuração da evidência sob o mesmo deadline ────────

def test_slow_web_gate_config_cut_by_evidence_deadline(ws_env, monkeypatch):
    # Configuração web lenta começa com saldo (200 ms) e excede o prazo: o
    # timeout corta a leitura em vez de deixar a fase passar do orçamento.
    # Nenhuma busca/agente/search_start inicia depois; terminal único.
    monkeypatch.setattr(chat_router, "EVIDENCE_BUDGET_SECONDS", 0.2)
    ws_env["state"]["tool_success"] = True
    ws_env["state"]["triage_needs_web"] = False
    ws_env["state"]["config_sleep_s"] = 0.6
    t0 = time.monotonic()
    cap = _run_ws(ws_env, _payload(WEATHER_ALERT_Q, web_search_mode="auto"))
    elapsed = time.monotonic() - t0
    # Leitura iniciada com saldo e cortada pelo prazo (não dormiu os 0,6s).
    assert ws_env["calls"]["config"] == 1
    assert ws_env["state"]["config_durations_s"]
    assert ws_env["state"]["config_durations_s"][0] < 0.45
    assert elapsed < 2.0
    assert ws_env["calls"]["web"] == 0
    assert ws_env["calls"]["provider"] == 1
    assert not [f for f in cap["frames"] if f.get("type") == "search_start"]
    terminals = [f for f in cap["frames"] if f.get("type") == "stream_end"]
    assert len(terminals) == 1 and terminals[0].get("outcome") == "success"
    # Complemento previsto não executado (gate desconhecido ≠ desabilitado).
    assert "evidence:absent" in (cap["fingerprint"] or "")
    assert cap["cache_response"] is False
    assert cap["terminal"].get("web_search_sources") == []
    # Aviso ao modelo no prompt: a busca NÃO foi executada por prazo, o ponto
    # ficou sem confirmação e não há fontes verificadas para ele — sem
    # alegar busca executada (nada de "ausente após busca").
    system = cap["system"]
    assert "BUSCA NÃO EXECUTADA POR PRAZO" in system
    assert "não chegou a ser executada" in system
    assert "sem confirmação" in system
    assert "não há fontes verificadas" in system
    assert "EVIDÊNCIA AUSENTE APÓS BUSCA" not in system


def test_tool_config_read_consumes_budget_skips_web_gate(ws_env, monkeypatch):
    # A leitura de ferramentas (meta/is_tools_globally_enabled) consome o
    # saldo antes da configuração web: nenhuma leitura de configuração web
    # pode começar depois do prazo (zero chamadas), e o gate desconhecido
    # classifica a busca prevista como não executada por prazo — nunca como
    # servidor desabilitado nem busca executada.
    monkeypatch.setattr(chat_router, "EVIDENCE_BUDGET_SECONDS", 0.2)
    ws_env["state"]["tool_success"] = True
    ws_env["state"]["triage_needs_web"] = True
    ws_env["state"]["tools_global_sleep_s"] = 0.6
    t0 = time.monotonic()
    cap = _run_ws(ws_env, _payload(WEATHER_ALERT_Q, web_search_mode="auto"))
    elapsed = time.monotonic() - t0
    assert ws_env["calls"]["tools_global"] == 1
    assert ws_env["state"]["tools_global_durations_s"]
    assert ws_env["state"]["tools_global_durations_s"][0] < 0.45
    assert ws_env["calls"]["config"] == 0  # gate web nunca lido após o prazo
    assert elapsed < 2.0
    assert ws_env["calls"]["web"] == 0
    assert ws_env["calls"]["provider"] == 1
    assert not [f for f in cap["frames"] if f.get("type") == "search_start"]
    terminals = [f for f in cap["frames"] if f.get("type") == "stream_end"]
    assert len(terminals) == 1 and terminals[0].get("outcome") == "success"
    assert "evidence:absent" in (cap["fingerprint"] or "")
    assert cap["cache_response"] is False
    # Aviso ao modelo no prompt: a busca NÃO foi executada por prazo, o ponto
    # ficou sem confirmação e não há fontes verificadas para ele — sem
    # alegar busca executada (nada de "ausente após busca").
    system = cap["system"]
    assert "BUSCA NÃO EXECUTADA POR PRAZO" in system
    assert "não chegou a ser executada" in system
    assert "sem confirmação" in system
    assert "não há fontes verificadas" in system
    assert "EVIDÊNCIA AUSENTE APÓS BUSCA" not in system


def test_off_skips_web_gate_read_preserves_independent_tool(ws_env, monkeypatch):
    # off: a leitura antecipada do gate web é pulada (zero leituras de
    # configuração web no turno) e a ferramenta independente entrega a
    # previsão mesmo com orçamento curto e config artificialmente lenta.
    monkeypatch.setattr(chat_router, "EVIDENCE_BUDGET_SECONDS", 0.2)
    ws_env["state"]["tool_success"] = True
    ws_env["state"]["triage_needs_web"] = False
    ws_env["state"]["config_sleep_s"] = 0.6
    cap = _run_ws(ws_env, _payload(
        "Qual a previsão do tempo em Vila Esperança amanhã?", web_search_mode="off",
    ))
    assert ws_env["calls"]["config"] == 0
    assert ws_env["calls"]["tool"] == 1
    assert ws_env["calls"]["web"] == 0
    assert ws_env["calls"]["provider"] == 1
    assert "chuva à tarde em Vila Esperança" in cap["system"]
    assert "EVIDÊNCIA PARCIAL" not in cap["system"]
    assert "EVIDÊNCIA AUSENTE" not in cap["system"]
    assert "evidence:" not in (cap["fingerprint"] or "")
