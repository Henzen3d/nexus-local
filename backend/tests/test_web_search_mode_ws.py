"""Contrato ``web_search_mode`` (meta-harness etapa 02, item 2) via WebSocket real.

Cobre, com provedores/busca/ferramentas falsos e SQLite descartável (conftest):
- ``off`` com a triagem recomendando busca: zero chamadas web primárias;
- ``off`` após falha de ferramenta: o fallback de busca também é bloqueado,
  mas a ferramenta independente continua executando;
- ``off`` no grounding do Fusion (mesmo com ``grounding_enabled`` na config);
- retry do mesmo ``request_id`` (retomada idempotente): nenhuma chamada nova;
- ``on`` com a busca desabilitada no servidor: zero chamadas web;
- ``auto`` e o legado (``web_search`` true/false/ausente) preservados, com
  precedência do campo novo quando ambos são enviados;
- valor inválido rejeitado na entrada WS, antes de iniciar o turno.
"""

from __future__ import annotations

import asyncio
import sqlite3
import time
import uuid
from unittest.mock import AsyncMock

import aiosqlite
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import database as dbmod
from backend.auth import create_access_token
from backend.orchestration.pre_router import IntentRouting
from backend.routers import chat as chat_router
from backend.tools.base import ToolResult


# ── resolução pura do modo ────────────────────────────────────────────────────

def test_resolve_web_search_mode_precedence_and_legacy():
    from backend.routers.chat import resolve_web_search_mode, web_search_mode_is_valid

    assert resolve_web_search_mode({}) == "auto"
    assert resolve_web_search_mode({"web_search": True}) == "on"
    assert resolve_web_search_mode({"web_search": False}) == "auto"
    assert resolve_web_search_mode({"web_search_mode": None, "web_search": True}) == "on"
    # Campo novo vence o legado quando ambos vêm no pedido.
    assert resolve_web_search_mode({"web_search_mode": "off", "web_search": True}) == "off"
    assert resolve_web_search_mode({"web_search_mode": "on", "web_search": False}) == "on"
    assert resolve_web_search_mode({"web_search_mode": "auto", "web_search": True}) == "auto"
    # Defensivo para chamadores internos (a entrada WS rejeita antes).
    assert resolve_web_search_mode({"web_search_mode": "bogus"}) == "off"

    assert web_search_mode_is_valid({})
    assert web_search_mode_is_valid({"web_search_mode": None})
    assert web_search_mode_is_valid({"web_search_mode": "auto"})
    assert not web_search_mode_is_valid({"web_search_mode": "sometimes"})
    assert not web_search_mode_is_valid({"web_search_mode": "OFF"})
    assert not web_search_mode_is_valid({"web_search_mode": ""})
    assert not web_search_mode_is_valid({"web_search_mode": 123})


def test_shadow_proposal_respects_client_off():
    from backend.orchestration.turn_policy import propose_turn_policy

    blocked_tool = propose_turn_policy(
        client_web_search=False, client_web_blocked=True, server_web_enabled=True,
        tool_families=("weather",),
    )
    assert blocked_tool.action == "tool_only"
    assert blocked_tool.reason == "client_web_off"
    assert blocked_tool.budget["web_calls"] == 0

    blocked_direct = propose_turn_policy(
        client_web_search=False, client_web_blocked=True, server_web_enabled=True,
    )
    assert blocked_direct.action == "direct_answer"
    assert blocked_direct.reason == "client_web_off"


# ── infra WS com fakes ────────────────────────────────────────────────────────

@pytest.fixture
async def ws_env(monkeypatch):
    await dbmod.init_db()
    chat_router._user_sockets.clear()
    user_id = f"wsm-{uuid.uuid4().hex[:8]}"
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

    calls = {"provider": 0, "web": 0, "tool": 0, "triage": 0}
    state = {
        "triage_needs_web": True,
        "server_enabled": True,
        "tool_success": False,
        "provider_fail_times": 0,
    }

    async def fake_resolve_and_stream(ws, db_, conversation_id, uid, model_id, provider_id, history, *args, **kwargs):
        calls["provider"] += 1
        if calls["provider"] <= state["provider_fail_times"]:
            raise RuntimeError("falha sintética do provedor após o aceite")
        await ws.send_json({"type": "stream_start", "conversation_id": conversation_id})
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
        return {
            "enabled": state["server_enabled"],
            "heuristic_enabled": True,
            "heuristic_sensitivity": "medium",
        }

    async def fake_web(*args, **kwargs):
        calls["web"] += 1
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
        if state["tool_success"] and family == "weather":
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
        "backend.tools.dispatcher.is_tools_globally_enabled", AsyncMock(return_value=True),
    )
    monkeypatch.setattr(chat_router, "run_post_turn_indexing", AsyncMock(), raising=False)

    yield {"user_id": user_id, "calls": calls, "state": state}
    chat_router._user_sockets.clear()


def _wait_no_aiosqlite_threads(timeout=10.0):
    import threading

    import aiosqlite.core as aio_core

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        alive = [
            t for t in threading.enumerate()
            if isinstance(t, aio_core.Connection) and t.is_alive()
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


def _terminals(frames):
    return [f for f in frames if f.get("type") == "stream_end"]


def _sync_scalar(sql, params=()):
    conn = sqlite3.connect(f"file:{dbmod.DB_PATH}?mode=ro", uri=True, timeout=5.0)
    try:
        row = conn.execute(sql, params).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def _wait_until(predicate, timeout=10.0, desc="condição"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError(f"timeout de {timeout}s aguardando {desc}")


def _payload(env_user_id, prompt, **extra):
    payload = {
        "request_id": f"wsm-req-{uuid.uuid4().hex[:10]}",
        "turn_id": f"wsm-turn-{uuid.uuid4().hex[:10]}",
        "conversation_id": None,
        "message": prompt,
        "model_id": "fake/model",
        "provider_id": "fake",
        "use_memory": False,
        "fusion": False,
    }
    payload.update(extra)
    return payload


def _run_ws(env, payloads: list[dict]):
    """Envia cada payload no mesmo socket e devolve as listas de frames por turno."""
    token = create_access_token(env["user_id"], env["user_id"], "user")
    app = FastAPI()
    app.include_router(chat_router.router)
    all_frames = []
    with TestClient(app) as client:
        with client.websocket_connect(f"/ws/chat?token={token}") as ws:
            assert ws.receive_json() == {"type": "ready"}
            for payload in payloads:
                ws.send_json(payload)
                all_frames.append(_collect_until_terminal(ws))
        _wait_no_aiosqlite_threads()
    return all_frames


ELECTION_Q = "Qual foi o resultado da eleição municipal de Vila Esperança?"
WEATHER_Q = "Qual a previsão do tempo em Vila Esperança amanhã?"


# ── cenários ──────────────────────────────────────────────────────────────────

def test_ws_off_blocks_triage_recommended_search(ws_env):
    """off + triagem needs_web_search=True → zero chamadas web (primária bloqueada)."""
    frames = _run_ws(ws_env, [_payload(
        ws_env["user_id"], ELECTION_Q, web_search_mode="off", web_search=True,
    )])[0]
    terms = _terminals(frames)
    assert len(terms) == 1 and terms[0].get("outcome") == "success"
    assert not any(f.get("type") == "search_start" for f in frames)
    assert ws_env["calls"]["web"] == 0
    assert ws_env["calls"]["provider"] == 1
    assert ws_env["calls"]["triage"] == 1  # a triagem rodou; o mode decidiu o gate


def test_ws_off_blocks_tool_fallback_search_but_tool_runs(ws_env):
    """off após falha de ferramenta: fallback de busca bloqueado; ferramenta roda."""
    ws_env["state"]["tool_success"] = False
    ws_env["state"]["triage_needs_web"] = False
    frames = _run_ws(ws_env, [_payload(
        ws_env["user_id"], WEATHER_Q, web_search_mode="off",
    )])[0]
    assert _terminals(frames)[0].get("outcome") == "success"
    assert ws_env["calls"]["tool"] == 1
    assert ws_env["calls"]["web"] == 0
    assert ws_env["calls"]["provider"] == 1


def test_ws_off_preserves_independent_tool(ws_env):
    """off não bloqueia ferramenta independente bem-sucedida."""
    ws_env["state"]["tool_success"] = True
    ws_env["state"]["triage_needs_web"] = False
    frames = _run_ws(ws_env, [_payload(
        ws_env["user_id"], WEATHER_Q, web_search_mode="off",
    )])[0]
    assert _terminals(frames)[0].get("outcome") == "success"
    assert ws_env["calls"]["tool"] == 1
    assert ws_env["calls"]["web"] == 0


def test_ws_auto_and_legacy_preserve_automatic_search(ws_env):
    """auto (e legado false/ausente) seguem as regras automáticas da triagem."""
    p_auto = _payload(ws_env["user_id"], ELECTION_Q, web_search_mode="auto", web_search=False)
    frames = _run_ws(ws_env, [p_auto])[0]
    assert _terminals(frames)[0].get("outcome") == "success"
    assert ws_env["calls"]["web"] == 1

    ws_env["calls"].update(provider=0, web=0, tool=0, triage=0)
    p_legacy_false = _payload(ws_env["user_id"], ELECTION_Q, web_search=False)
    _run_ws(ws_env, [p_legacy_false])
    assert ws_env["calls"]["web"] == 1

    ws_env["calls"].update(provider=0, web=0, tool=0, triage=0)
    p_legacy_absent = _payload(ws_env["user_id"], ELECTION_Q)
    _run_ws(ws_env, [p_legacy_absent])
    assert ws_env["calls"]["web"] == 1


def test_ws_new_field_precedence_over_legacy(ws_env):
    """web_search_mode vence web_search em ambos os sentidos."""
    # mode=on + legado false → busca explícita roda.
    _run_ws(ws_env, [_payload(
        ws_env["user_id"], "Conte sobre Vila Esperança",
        web_search_mode="on", web_search=False,
    )])
    assert ws_env["calls"]["web"] == 1

    ws_env["calls"].update(provider=0, web=0, tool=0, triage=0)
    ws_env["state"]["triage_needs_web"] = False
    # mode=auto + legado true → o true legado NÃO vira pedido explícito; sem
    # sinal automático (triagem/health desligados p/ esta conversa), não busca.
    _run_ws(ws_env, [_payload(
        ws_env["user_id"], "Conte sobre Vila Esperança",
        web_search_mode="auto", web_search=True,
    )])
    assert ws_env["calls"]["web"] == 0


def test_ws_on_with_server_disabled_makes_zero_web_calls(ws_env):
    """Gate do servidor prevalece: on com busca desabilitada → zero web."""
    ws_env["state"]["server_enabled"] = False
    frames = _run_ws(ws_env, [_payload(
        ws_env["user_id"], ELECTION_Q, web_search_mode="on", web_search=False,
    )])[0]
    assert _terminals(frames)[0].get("outcome") == "success"
    assert ws_env["calls"]["web"] == 0
    assert ws_env["calls"]["provider"] == 1


def test_ws_invalid_mode_rejected_before_turn(ws_env):
    """Valor inválido: erro + stream_end invalid_request, sem triagem/web/provider."""
    token = create_access_token(ws_env["user_id"], ws_env["user_id"], "user")
    app = FastAPI()
    app.include_router(chat_router.router)
    with TestClient(app) as client:
        with client.websocket_connect(f"/ws/chat?token={token}") as ws:
            assert ws.receive_json() == {"type": "ready"}
            ws.send_json(_payload(
                ws_env["user_id"], ELECTION_Q, web_search_mode="sometimes",
            ))
            frames = _collect_until_terminal(ws)
            errors = [f for f in frames if f.get("type") == "error"]
            terms = _terminals(frames)
            assert len(errors) == 1 and "web_search_mode inválido" in errors[0].get("message", "")
            assert len(terms) == 1 and terms[0].get("reason") == "invalid_request"
            # Socket continua vivo e nenhum turno foi iniciado.
            ws.send_json({"type": "ping"})
            assert ws.receive_json() == {"type": "pong"}
        _wait_no_aiosqlite_threads()
    assert ws_env["calls"] == {"provider": 0, "web": 0, "tool": 0, "triage": 0}


def test_ws_retry_same_request_off_no_new_web_calls(ws_env):
    """Retry/retomada com o mesmo request_id (off): deduplicado, zero web nas duas."""
    payload = _payload(ws_env["user_id"], ELECTION_Q, web_search_mode="off")
    token = create_access_token(ws_env["user_id"], ws_env["user_id"], "user")
    app = FastAPI()
    app.include_router(chat_router.router)
    with TestClient(app) as client:
        with client.websocket_connect(f"/ws/chat?token={token}") as ws:
            assert ws.receive_json() == {"type": "ready"}
            ws.send_json(dict(payload))
            first = _collect_until_terminal(ws)
            assert _terminals(first)[0].get("outcome") == "success"
            _wait_until(
                lambda: _sync_scalar(
                    "SELECT status FROM chat_turn_state WHERE user_id = ? AND request_id = ?",
                    (ws_env["user_id"], payload["request_id"]),
                ) == "completed",
                desc="turno off concluído antes do retry",
            )
            # Cliente repete exatamente o mesmo pedido (mesmo request_id).
            ws.send_json(dict(payload))
            second = _collect_until_terminal(ws)
            assert _terminals(second)[0].get("outcome") == "success"
        _wait_no_aiosqlite_threads()
    assert ws_env["calls"]["web"] == 0
    assert ws_env["calls"]["provider"] == 1  # retry deduplicado: sem novo turno


def _recorded_mode(user_id, request_id):
    return _sync_scalar(
        "SELECT web_search_mode FROM chat_turn_state WHERE user_id = ? AND request_id = ?",
        (user_id, request_id),
    )


def test_ws_resume_reuses_recorded_off_when_field_missing_or_conflicting(ws_env):
    """Aceite com off falha após persistir; retries executam com o modo gravado.

    Tentativa 2 reenvia o mesmo request_id **sem** web_search_mode e com
    web_search=false (cliente que perdeu o snapshot local); a tentativa 3
    conflita com on. As três executam (provedor chamado) com zero web, e o
    modo gravado permanece "off". Um request_id novo com on busca normalmente.
    """
    ws_env["state"]["provider_fail_times"] = 2
    base = _payload(ws_env["user_id"], ELECTION_Q, web_search_mode="off")
    request_id = base["request_id"]

    token = create_access_token(ws_env["user_id"], ws_env["user_id"], "user")
    app = FastAPI()
    app.include_router(chat_router.router)
    with TestClient(app) as client:
        with client.websocket_connect(f"/ws/chat?token={token}") as ws:
            assert ws.receive_json() == {"type": "ready"}

            # 1) aceite com off; provedor falha depois que o pedido persistiu.
            ws.send_json(dict(base))
            first = _collect_until_terminal(ws)
            assert _terminals(first)[0].get("outcome") == "error"
            assert ws_env["calls"]["provider"] == 1 and ws_env["calls"]["web"] == 0
            _wait_until(lambda: _recorded_mode(ws_env["user_id"], request_id) == "off",
                        desc="modo off gravado no primeiro aceite")

            # 2) retry sem web_search_mode e com web_search=false: executa, sem web.
            retry = {k: v for k, v in base.items() if k != "web_search_mode"}
            retry["web_search"] = False
            ws.send_json(retry)
            second = _collect_until_terminal(ws)
            assert _terminals(second)[0].get("outcome") == "error"  # provedor falha de novo
            assert ws_env["calls"]["provider"] == 2 and ws_env["calls"]["web"] == 0
            assert _recorded_mode(ws_env["user_id"], request_id) == "off"

            # 3) retry conflitante com on: o gravado (off) vence; executa e conclui.
            conflict = {**base, "web_search_mode": "on", "web_search": True}
            ws.send_json(conflict)
            third = _collect_until_terminal(ws)
            assert _terminals(third)[0].get("outcome") == "success"
            assert ws_env["calls"]["provider"] == 3 and ws_env["calls"]["web"] == 0
            assert _recorded_mode(ws_env["user_id"], request_id) == "off"

            # 4) pedido novo (request_id novo) com on: escolha nova vale.
            fresh = _payload(ws_env["user_id"], ELECTION_Q, web_search_mode="on")
            ws.send_json(fresh)
            fourth = _collect_until_terminal(ws)
            assert _terminals(fourth)[0].get("outcome") == "success"
            assert ws_env["calls"]["provider"] == 4 and ws_env["calls"]["web"] == 1
            assert _recorded_mode(ws_env["user_id"], fresh["request_id"]) == "on"
        _wait_no_aiosqlite_threads()


def test_ws_legacy_record_without_mode_uses_payload(ws_env):
    """Registro antigo sem modo gravado (NULL): comportamento legado do payload."""
    import asyncio as _asyncio

    async def _seed_legacy_row():
        db = await dbmod.get_db()
        try:
            await dbmod.upsert_chat_turn_state(
                db, user_id=ws_env["user_id"], request_id="legacy-req-1", status="failed",
            )
        finally:
            await db.close()

    _asyncio.run(_seed_legacy_row())
    assert _sync_scalar(
        "SELECT web_search_mode FROM chat_turn_state WHERE user_id = ? AND request_id = ?",
        (ws_env["user_id"], "legacy-req-1"),
    ) is None

    payload = _payload(ws_env["user_id"], ELECTION_Q, web_search=False)
    payload["request_id"] = "legacy-req-1"
    frames = _run_ws(ws_env, [payload])[0]
    assert _terminals(frames)[0].get("outcome") == "success"
    # Legado false/ausente permite a rota automática (triagem) e grava o modo efetivo.
    assert ws_env["calls"]["web"] == 1
    assert _recorded_mode(ws_env["user_id"], "legacy-req-1") == "auto"


@pytest.mark.asyncio
async def test_chat_turn_state_web_search_mode_migration_and_first_writer_wins(tmp_path, monkeypatch):
    """Banco antigo (sem a coluna): init_db migra; legado lê None; 1º modo vence."""
    db_path = tmp_path / "legacy_turn_state.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE chat_turn_state (
            id TEXT PRIMARY KEY, user_id TEXT NOT NULL, request_id TEXT NOT NULL,
            conversation_id TEXT, project_id TEXT, user_message_id TEXT,
            assistant_message_id TEXT, status TEXT NOT NULL DEFAULT 'accepted',
            partial_content TEXT DEFAULT '', model_id TEXT, provider_id TEXT,
            error_message TEXT, tool_effects_json TEXT,
            created_at TEXT DEFAULT (datetime('now')),
            updated_at TEXT DEFAULT (datetime('now')),
            UNIQUE(user_id, request_id)
        )
        """
    )
    conn.execute(
        "INSERT INTO chat_turn_state(id, user_id, request_id, status) VALUES ('r1', 'u-old', 'req-old', 'failed')"
    )
    conn.commit()
    conn.close()

    monkeypatch.setattr(dbmod, "DB_PATH", db_path)
    await dbmod.init_db()

    db = await dbmod.get_db()
    try:
        async with db.execute("PRAGMA table_info(chat_turn_state)") as cur:
            columns = {row[1] for row in await cur.fetchall()}
        assert "web_search_mode" in columns

        legacy = await dbmod.get_chat_turn_state(db, "u-old", "req-old")
        assert legacy is not None and legacy["web_search_mode"] is None

        await dbmod.upsert_chat_turn_state(
            db, user_id="u-old", request_id="req-old", status="accepted", web_search_mode="off",
        )
        await dbmod.upsert_chat_turn_state(
            db, user_id="u-old", request_id="req-old", status="streaming", web_search_mode="on",
        )
        state = await dbmod.get_chat_turn_state(db, "u-old", "req-old")
        assert state["web_search_mode"] == "off"  # primeiro valor gravado vence
        assert state["status"] == "streaming"     # status continua atualizando
    finally:
        await db.close()


# ── Fusion: grounding bloqueado por off ──────────────────────────────────────

async def _seed_fusion_db(db_path) -> dict[str, str]:
    await dbmod.init_db()
    conv_id = str(uuid.uuid4())
    user_id = "u-wsm-fusion"
    async with aiosqlite.connect(db_path) as db:
        await db.execute("UPDATE providers SET enabled = 0")
        await db.execute("UPDATE models SET enabled = 0")
        await db.executemany(
            "INSERT OR REPLACE INTO providers(id, name, base_url, is_free, enabled, api_key) "
            "VALUES (?, ?, 'https://example.invalid', 1, 1, ?)",
            [("p1", "Prov1", "k-p1"), ("p2", "Prov2", "k-p2"), ("p_judge", "ProvJudge", "k-pj")],
        )
        await db.executemany(
            "INSERT OR REPLACE INTO user_api_keys(user_id, provider_id, api_key) VALUES (?, ?, ?)",
            [(user_id, "p1", "k-p1"), (user_id, "p2", "k-p2"), (user_id, "p_judge", "k-pj")],
        )
        await db.executemany(
            "INSERT OR REPLACE INTO models(id, provider_id, name, display_name, context_length, confirmed_free, enabled) "
            "VALUES (?, ?, ?, ?, 131072, 1, 1)",
            [("p1/m1", "p1", "m1", "Model 1"), ("p2/m2", "p2", "m2", "Model 2"),
             ("p_judge/m_judge", "p_judge", "m_judge", "Judge")],
        )
        await db.executemany(
            "INSERT OR REPLACE INTO model_rankings(model_id, nexuslocal_score) VALUES (?, ?)",
            [("p1/m1", 80), ("p2/m2", 80), ("p_judge/m_judge", 70)],
        )
        await db.execute(
            "INSERT OR REPLACE INTO users(id, username, password_hash, role) VALUES (?, 'wsmfusion', 'h', 'user')",
            (user_id,),
        )
        await db.execute(
            "INSERT OR REPLACE INTO conversations(id, user_id, title, model_id, provider_id) "
            "VALUES (?, ?, 'Fusion WSM', 'p_judge/m_judge', 'p_judge')",
            (conv_id, user_id),
        )
        # Grounding HABILITADO na config do Fusion e busca do servidor habilitada:
        # só o web_search_mode="off" do cliente pode bloquear a verificação.
        await db.execute(
            "INSERT OR REPLACE INTO fusion_config(id, judge_provider_id, judge_model_id, enabled, grounding_enabled) "
            "VALUES (1, 'p_judge', 'p_judge/m_judge', 1, 1)"
        )
        await db.execute("DELETE FROM fusion_models")
        await db.execute(
            "INSERT INTO fusion_models(provider_id, model_id, position) VALUES ('p1', 'p1/m1', 0), ('p2', 'p2/m2', 1)"
        )
        await db.execute(
            "INSERT OR REPLACE INTO web_search_config(id, enabled, heuristic_enabled) VALUES (1, 1, 0)"
        )
        await db.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES ('tool_auto_detection', 'true')"
        )
        await db.commit()
    return {"user_id": user_id, "conv_id": conv_id}


def test_ws_fusion_off_blocks_grounding_even_when_enabled(tmp_path, monkeypatch):
    """off no Fusion: nem a busca primária nem o grounding disparam (config ligada).

    Turno de controle (auto, sem sinal de busca primária) prova que o fake de
    grounding é alcançável: lá a verificação roda uma vez.
    """
    from backend.ranking.admission import admission_controller
    from backend.ranking.health_registry import health_registry
    from backend.ranking.token_bucket import token_bucket_manager

    token_bucket_manager.reset()
    admission_controller.reset()
    health_registry._records.clear()

    db_path = tmp_path / "wsm_fusion.db"
    monkeypatch.setattr(dbmod, "DB_PATH", db_path)
    seed = asyncio.run(_seed_fusion_db(db_path))
    conv_id, user_id = seed["conv_id"], seed["user_id"]

    calls = {"web": 0, "fusion_web": 0, "claims": 0}
    triage_state = {"needs_web": True}

    class FakeProvider:
        def __init__(self, pid):
            self.pid = pid

        async def stream_chat(self, **kwargs):
            if self.pid == "p_judge":
                yield "Resposta consolidada sintética do Juiz."
            else:
                yield f"Proposta sintética de {self.pid}\n[CONFIANCA: alta — certo]"

    async def fake_get_provider(pid, conn, user_id=None):
        return FakeProvider(pid)

    async def fake_web(*args, **kwargs):
        calls["web"] += 1
        return {
            "search_results": [{"url": "https://example.org/f", "title": "Fonte",
                                "snippet": "Evidência sintética."}],
            "scraped_pages": [], "executed_queries": ["q"], "metrics": {"results_returned": 1},
        }

    async def fake_fusion_search(query, db, cfg, **kwargs):
        calls["fusion_web"] += 1
        return [{"title": "Fonte", "url": "https://example.org/f", "snippet": "Evidência sintética."}]

    async def fake_claims(*args, **kwargs):
        calls["claims"] += 1
        return ["fato verificável sobre Vila Esperança"]

    async def fake_triage(*args, **kwargs):
        return IntentRouting(
            intent_tier="specific_lookup", reasoning_effort="medium",
            needs_web_search=triage_state["needs_web"],
            search_queries=["eleição Vila Esperança resultado"] if triage_state["needs_web"] else [],
            triage_source="heuristic_rules",
        )

    monkeypatch.setattr("backend.fusion.orchestrator.get_provider", fake_get_provider)
    monkeypatch.setattr("backend.fusion.orchestrator._precisa_refinar", lambda *a, **kw: False)
    monkeypatch.setattr("backend.fusion.orchestrator._detectar_claims_verificaveis", fake_claims)
    monkeypatch.setattr("backend.web_search.resolve_and_execute_search", fake_fusion_search)
    monkeypatch.setattr(chat_router, "execute_agentic_search", fake_web)
    monkeypatch.setattr("backend.orchestration.pre_router.run_pre_router_triage", fake_triage)
    monkeypatch.setattr(chat_router, "run_post_turn_indexing", AsyncMock(), raising=False)

    token = create_access_token(user_id, "wsmfusion", "user")
    app = FastAPI()
    app.include_router(chat_router.router)

    def _fusion_payload(mode):
        return {
            "request_id": f"wsm-fus-{uuid.uuid4().hex[:10]}",
            "turn_id": f"wsm-fus-turn-{uuid.uuid4().hex[:10]}",
            "conversation_id": conv_id,
            "message": "Conte sobre Vila Esperança",
            "model_id": "p_judge/m_judge",
            "provider_id": "p_judge",
            "use_memory": False,
            "fusion": True,
            "web_search_mode": mode,
            "web_search": True,
        }

    with TestClient(app) as client:
        with client.websocket_connect(f"/ws/chat?token={token}") as ws:
            assert ws.receive_json() == {"type": "ready"}
            # off (com legado true conflitante): grounding não roda apesar da config.
            ws.send_json(_fusion_payload("off"))
            off_frames = _collect_until_terminal(ws)
            assert _terminals(off_frames)[0].get("outcome") == "success"
            assert calls == {"web": 0, "fusion_web": 0, "claims": 0}, calls

            # Controle: auto sem busca primária → grounding do Fusion roda 1x.
            triage_state["needs_web"] = False
            ws.send_json(_fusion_payload("auto"))
            auto_frames = _collect_until_terminal(ws)
            assert _terminals(auto_frames)[0].get("outcome") == "success"
        _wait_no_aiosqlite_threads()

    assert calls["web"] == 0, calls  # primária continuou fora nos dois turnos
    assert calls["claims"] == 1, calls
    assert calls["fusion_web"] >= 1, calls


@pytest.mark.asyncio
async def test_turn_status_and_latest_incomplete_expose_recorded_mode(tmp_path, monkeypatch):
    """Retomada pós-reload: turn-status e pending_turn expõem o modo gravado."""
    from backend.routers import conversations as conv_router

    db_path = tmp_path / "wsm_turn_status.db"
    monkeypatch.setattr(dbmod, "DB_PATH", db_path)
    await dbmod.init_db()

    user_id = "u-wsm-status"
    conv_id = str(uuid.uuid4())
    request_id = "req-wsm-status-1"
    async with aiosqlite.connect(db_path) as db:
        await db.execute(
            "INSERT INTO users (id, username, password_hash, role) VALUES (?, 'wsmstatus', 'h', 'user')",
            (user_id,),
        )
        await db.execute(
            "INSERT INTO conversations (id, user_id, title) VALUES (?, ?, 'WSM status')",
            (conv_id, user_id),
        )
        await dbmod.upsert_chat_turn_state(
            db, user_id=user_id, request_id=request_id, conversation_id=conv_id,
            status="failed", web_search_mode="off",
        )
        await db.commit()

    db = await dbmod.get_db()
    try:
        latest = await dbmod.get_latest_incomplete_turn_for_conversation(db, user_id, conv_id)
    finally:
        await db.close()
    assert latest is not None and latest["web_search_mode"] == "off"

    token = create_access_token(user_id, "wsmstatus", "user")
    app = FastAPI()
    app.include_router(conv_router.router)
    with TestClient(app) as client:
        res = client.get(
            f"/api/conversations/turn-status?request_id={request_id}",
            headers={"Authorization": f"Bearer {token}"},
        )
    assert res.status_code == 200
    data = res.json()
    assert data["found"] is True
    assert data["web_search_mode"] == "off"
