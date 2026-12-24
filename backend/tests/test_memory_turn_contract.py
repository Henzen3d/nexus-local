"""Contrato ``use_memory`` (meta-harness etapa 03) — memória pessoal por turno.

Cobre, com provedores/triagem/ferramentas falsos e SQLite descartável:

- ``use_memory=false`` exclui perfil/fatos pessoais do contexto entregue ao
  modelo no chat comum e no Fusion, preservando histórico/anexos/projeto;
- a escolha do primeiro aceite é gravada em ``chat_turn_state`` e vence
  retry/reconexão do mesmo ``request_id`` mesmo com payload ausente/divergente;
- um novo ``request_id`` pode escolher diferente; cliente/registro legado
  (sem o campo / sem a coluna) mantém o comportamento anterior;
- cache quente: resposta gerada com memória ligada não é reaproveitada por
  turno com memória desligada (e vice-versa);
- o job de fim de turno não é enfileirado com memória desligada; a extração
  (job e rotina de ociosas) ignora mensagens de turnos inelegíveis, inclusive
  quando um turno posterior religa a memória, sem apagar histórico/fatos;
- isolamento de fatos entre projetos permanece válido nos dois estados.
"""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from unittest.mock import AsyncMock

import aiosqlite
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import database as dbmod
from backend import memory as mem_mod
from backend.auth import create_access_token
from backend.context.request_context import RequestContext
from backend.orchestration import build_context as ctx_mod
from backend.orchestration.pre_router import IntentRouting
from backend.routers import chat as chat_router
from backend.tools.base import ToolResult

PERSONAL_FACT = "No projeto usamos o framework MARCADOR_MEMORIA_PESSOAL_ALFA"
PERSONAL_QUERY = "Qual framework devo usar no projeto?"


# ── infraestrutura compartilhada ─────────────────────────────────────────────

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


def _wait_no_aiosqlite_threads(timeout=10.0):
    """Aguarda as conexões aiosqlite do turno fecharem antes de encerrar o TestClient.

    Só considera threads que ainda mantêm conexão aberta (``_conn`` válido):
    threads órfãs de outros módulos de teste (loop já fechado, sem conexão)
    não pertencem a este turno e não devem invalidar a asserção.
    """
    import threading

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


def _collect_until_terminal(ws, limit=160):
    frames = []
    for _ in range(limit):
        frame = ws.receive_json()
        frames.append(frame)
        if frame.get("type") == "stream_end":
            break
    return frames


def _terminals(frames):
    return [f for f in frames if f.get("type") == "stream_end"]


def _tokens(frames):
    return [str(f.get("content") or "") for f in frames if f.get("type") == "token"]


def _payload(user_id, prompt, **extra):
    payload = {
        "request_id": f"mem-req-{uuid.uuid4().hex[:10]}",
        "turn_id": f"mem-turn-{uuid.uuid4().hex[:10]}",
        "conversation_id": None,
        "message": prompt,
        "model_id": "fake/model",
        "provider_id": "fake",
        "use_memory": True,
        "fusion": False,
    }
    payload.update(extra)
    return payload


def _run_ws(env, payloads: list[dict]):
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


async def _seed_personal_fact(user_id: str, fact: str = PERSONAL_FACT, key: str = "tech.framework") -> None:
    fact_id = await dbmod.add_memory_fact(user_id, "tech", fact, key, scope="global")
    assert fact_id
    async with aiosqlite.connect(dbmod.DB_PATH) as db:
        await db.execute("UPDATE user_memory SET is_pinned = 1 WHERE id = ?", (fact_id,))
        await db.commit()


@pytest.fixture
async def memory_env(monkeypatch):
    await dbmod.init_db()
    chat_router._user_sockets.clear()
    user_id = f"mem-{uuid.uuid4().hex[:8]}"
    db = await dbmod.get_db()
    try:
        await db.execute(
            "INSERT INTO users (id, username, password_hash, role) VALUES (?, ?, 'x', 'user')",
            (user_id, user_id),
        )
        # Cache determinístico e offline: só exato, sem FastEmbed.
        for key, value in (
            ("enabled", "true"),
            ("exact_enabled", "true"),
            ("semantic_enabled", "false"),
        ):
            await db.execute(
                "INSERT OR REPLACE INTO cache_settings (key, value) VALUES (?, ?)",
                (key, value),
            )
        await db.commit()
    finally:
        await db.close()

    monkeypatch.setattr(dbmod, "_try_embed_fact", lambda _text: None)
    await _seed_personal_fact(user_id)

    calls = {
        "provider": 0,
        "prompts": [],
        "fingerprints": [],
        "cache_hits": [],
    }
    state = {"fail_times": 0, "use_cache": False}

    async def fake_resolve_and_stream(
        ws, db_, conversation_id, uid, model_id, provider_id, history,
        context_fingerprint=None, bypass_cache=False, **kwargs,
    ):
        calls["prompts"].append(json.dumps(history, ensure_ascii=False))
        calls["fingerprints"].append(context_fingerprint)

        if state["use_cache"]:
            from backend.cache.manager import cache_manager
            hit = await cache_manager.get(
                model_id, history,
                context_fingerprint=context_fingerprint,
                user_id=uid,
            )
            if hit and hit.response:
                calls["cache_hits"].append(hit.cache_type)
                await ws.send_json({"type": "stream_start", "conversation_id": conversation_id})
                await ws.send_json({"type": "token", "content": hit.response})
                return hit.response, hit, model_id, provider_id

        calls["provider"] += 1
        if calls["provider"] <= state["fail_times"]:
            raise RuntimeError("falha sintética do provedor após o aceite")

        response = f"RESP_{calls['provider']}"
        await ws.send_json({"type": "stream_start", "conversation_id": conversation_id})
        await ws.send_json({"type": "token", "content": response})
        if state["use_cache"]:
            from backend.cache.manager import cache_manager
            await cache_manager.set(
                model_id, history, response,
                context_fingerprint=context_fingerprint,
                user_id=uid,
            )
        return response, None, model_id, provider_id

    async def fake_triage(*args, **kwargs):
        return IntentRouting(
            intent_tier="specific_lookup",
            reasoning_effort="medium",
            needs_web_search=False,
            search_queries=[],
            strict_constraints=[],
            mode_status_pt="",
            triage_source="heuristic_rules",
            latency_ms=0.0,
        )

    async def fake_get_web_search_config(_db):
        return {"enabled": False, "heuristic_enabled": False, "heuristic_sensitivity": "medium"}

    async def fake_dispatch(family, params, **kwargs):
        return ToolResult(success=False, family=family, provider_id="fake", data={}, error="no_data")

    monkeypatch.setattr(chat_router, "resolve_and_stream", fake_resolve_and_stream)
    monkeypatch.setattr("backend.orchestration.pre_router.run_pre_router_triage", fake_triage)
    monkeypatch.setattr(chat_router, "get_web_search_config", fake_get_web_search_config)
    monkeypatch.setattr(chat_router, "run_post_turn_indexing", AsyncMock(), raising=False)
    monkeypatch.setattr(chat_router, "wake_background_worker", lambda: None)
    monkeypatch.setattr("backend.tools.dispatcher.dispatch_tool", fake_dispatch)
    monkeypatch.setattr(
        "backend.tools.dispatcher.is_tools_globally_enabled", AsyncMock(return_value=False),
    )

    yield {"user_id": user_id, "calls": calls, "state": state}
    chat_router._user_sockets.clear()


# ── persistência por request_id ──────────────────────────────────────────────

@pytest.mark.asyncio
async def test_migration_and_first_writer_wins_for_memory_enabled(tmp_path, monkeypatch):
    """Banco antigo sem as colunas: init_db migra e o 1º valor de memory_enabled vence."""
    db_path = tmp_path / "legacy_memory_turn.db"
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
        """
        CREATE TABLE messages (
            id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL,
            role TEXT NOT NULL, content TEXT NOT NULL,
            model_id TEXT, provider TEXT,
            created_at TEXT DEFAULT (datetime('now'))
        )
        """
    )
    conn.execute(
        "INSERT INTO chat_turn_state(id, user_id, request_id, status) VALUES ('r1', 'u-old', 'req-old', 'failed')"
    )
    conn.execute(
        "INSERT INTO messages(id, conversation_id, role, content) VALUES ('m-old', 'c-old', 'user', 'oi')"
    )
    conn.commit()
    conn.close()

    monkeypatch.setattr(dbmod, "DB_PATH", db_path)
    await dbmod.init_db()

    db = await dbmod.get_db()
    try:
        async with db.execute("PRAGMA table_info(chat_turn_state)") as cur:
            turn_cols = {row[1] for row in await cur.fetchall()}
        async with db.execute("PRAGMA table_info(messages)") as cur:
            msg_cols = {row[1] for row in await cur.fetchall()}
        assert "memory_enabled" in turn_cols
        assert "memory_eligible" in msg_cols

        async with db.execute("SELECT memory_eligible FROM messages WHERE id = 'm-old'") as cur:
            assert (await cur.fetchone())[0] == 1

        legacy = await dbmod.get_chat_turn_state(db, "u-old", "req-old")
        assert legacy is not None and legacy["memory_enabled"] is None

        await dbmod.upsert_chat_turn_state(
            db, user_id="u-old", request_id="req-old", memory_enabled=0,
        )
        await dbmod.upsert_chat_turn_state(
            db, user_id="u-old", request_id="req-old", memory_enabled=1,
        )
        assert (await dbmod.get_chat_turn_state(db, "u-old", "req-old"))["memory_enabled"] == 0

        await dbmod.upsert_chat_turn_state(
            db, user_id="u-old", request_id="req-new", memory_enabled=1,
        )
        assert (await dbmod.get_chat_turn_state(db, "u-old", "req-new"))["memory_enabled"] == 1
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_turn_status_e_pending_expoem_escolha_gravada_e_legado_null(tmp_path, monkeypatch):
    """Retomada: turn-status/pending_turn expõem false explícito e null legado."""
    from backend.routers import conversations as conv_router

    db_path = tmp_path / "memory_turn_status.db"
    monkeypatch.setattr(dbmod, "DB_PATH", db_path)
    await dbmod.init_db()

    user_id = "u-mem-status"
    off_conv = str(uuid.uuid4())
    legacy_conv = str(uuid.uuid4())
    off_req = "req-mem-off-status"
    legacy_req = "req-mem-legacy-status"
    await _seed_conversation(user_id, off_conv)
    await _seed_conversation(user_id, legacy_conv)

    async with aiosqlite.connect(db_path) as db:
        await dbmod.upsert_chat_turn_state(
            db, user_id=user_id, request_id=off_req, conversation_id=off_conv,
            status="failed", memory_enabled=0,
        )
        await dbmod.upsert_chat_turn_state(
            db, user_id=user_id, request_id=legacy_req, conversation_id=legacy_conv,
            status="failed",
        )
        await db.commit()

    db = await dbmod.get_db()
    try:
        latest_off = await dbmod.get_latest_incomplete_turn_for_conversation(db, user_id, off_conv)
        latest_legacy = await dbmod.get_latest_incomplete_turn_for_conversation(db, user_id, legacy_conv)
    finally:
        await db.close()

    assert latest_off is not None
    assert latest_off["use_memory"] is False
    assert latest_off["memory_enabled"] is False
    assert latest_legacy is not None
    assert latest_legacy["use_memory"] is None
    assert latest_legacy["memory_enabled"] is None

    token = create_access_token(user_id, user_id, "user")
    app = FastAPI()
    app.include_router(conv_router.router)
    with TestClient(app) as client:
        off_res = client.get(
            f"/api/conversations/turn-status?request_id={off_req}",
            headers={"Authorization": f"Bearer {token}"},
        )
        legacy_res = client.get(
            f"/api/conversations/turn-status?request_id={legacy_req}",
            headers={"Authorization": f"Bearer {token}"},
        )

    assert off_res.status_code == 200
    off_data = off_res.json()
    assert off_data["found"] is True
    assert off_data["use_memory"] is False
    assert off_data["memory_enabled"] is False

    assert legacy_res.status_code == 200
    legacy_data = legacy_res.json()
    assert legacy_data["found"] is True
    assert legacy_data["use_memory"] is None
    assert legacy_data["memory_enabled"] is None


def _recorded_memory(user_id, request_id):
    return _sync_scalar(
        "SELECT memory_enabled FROM chat_turn_state WHERE user_id = ? AND request_id = ?",
        (user_id, request_id),
    )


def test_ws_memory_off_excludes_personal_fact_and_records_choice(memory_env):
    """off não injeta fato pessoal; on injeta; a escolha fica gravada por request_id."""
    off = _payload(memory_env["user_id"], PERSONAL_QUERY, use_memory=False)
    frames = _run_ws(memory_env, [off])[0]
    assert _terminals(frames)[0].get("outcome") == "success"
    assert PERSONAL_FACT not in memory_env["calls"]["prompts"][0]
    assert "mem:off" in memory_env["calls"]["fingerprints"][0]
    assert _recorded_memory(memory_env["user_id"], off["request_id"]) == 0

    on = _payload(memory_env["user_id"], PERSONAL_QUERY, use_memory=True)
    frames = _run_ws(memory_env, [on])[0]
    assert _terminals(frames)[0].get("outcome") == "success"
    assert PERSONAL_FACT in memory_env["calls"]["prompts"][1]
    assert "mem:on" in memory_env["calls"]["fingerprints"][1]
    assert _recorded_memory(memory_env["user_id"], on["request_id"]) == 1


def test_ws_retry_after_failure_and_reconnect_reuse_recorded_off(memory_env):
    """Falha + retry/reconexão do mesmo request_id preservam a escolha off do 1º aceite."""
    memory_env["state"]["fail_times"] = 1
    first = _payload(memory_env["user_id"], PERSONAL_QUERY, use_memory=False)
    request_id = first["request_id"]

    frames = _run_ws(memory_env, [first])[0]
    assert _terminals(frames)[0].get("outcome") == "error"
    _wait_until(
        lambda: _recorded_memory(memory_env["user_id"], request_id) == 0,
        desc="escolha off gravada no primeiro aceite",
    )
    assert PERSONAL_FACT not in memory_env["calls"]["prompts"][0]

    # Reconexão em socket novo, mesmo request_id, payload conflitante (on).
    retry = {**first, "use_memory": True, "turn_id": f"mem-turn-{uuid.uuid4().hex[:10]}"}
    frames = _run_ws(memory_env, [retry])[0]
    assert _terminals(frames)[0].get("outcome") == "success"
    assert memory_env["calls"]["provider"] == 2
    assert PERSONAL_FACT not in memory_env["calls"]["prompts"][1]
    assert "mem:off" in memory_env["calls"]["fingerprints"][1]
    assert _recorded_memory(memory_env["user_id"], request_id) == 0

    # Pedido novo pode escolher diferente.
    fresh = _payload(memory_env["user_id"], PERSONAL_QUERY, use_memory=True)
    frames = _run_ws(memory_env, [fresh])[0]
    assert _terminals(frames)[0].get("outcome") == "success"
    assert PERSONAL_FACT in memory_env["calls"]["prompts"][2]
    assert _recorded_memory(memory_env["user_id"], fresh["request_id"]) == 1


def test_ws_legacy_client_without_use_memory_keeps_memory_on(memory_env):
    """Cliente legado (campo ausente) mantém o padrão ligado e grava 1."""
    payload = _payload(memory_env["user_id"], PERSONAL_QUERY)
    payload.pop("use_memory")
    frames = _run_ws(memory_env, [payload])[0]
    assert _terminals(frames)[0].get("outcome") == "success"
    assert PERSONAL_FACT in memory_env["calls"]["prompts"][0]
    assert _recorded_memory(memory_env["user_id"], payload["request_id"]) == 1


def test_ws_warm_cache_isolated_between_memory_on_and_off(memory_env):
    """Turno off não reaproveita a resposta quente gerada com memória ligada."""
    memory_env["state"]["use_cache"] = True
    user = memory_env["user_id"]

    on = _payload(user, PERSONAL_QUERY, use_memory=True)
    frames_on = _run_ws(memory_env, [on])[0]
    assert _terminals(frames_on)[0].get("outcome") == "success"
    assert _tokens(frames_on) == ["RESP_1"]
    assert memory_env["calls"]["provider"] == 1

    off1 = _payload(user, PERSONAL_QUERY, use_memory=False)
    frames_off1 = _run_ws(memory_env, [off1])[0]
    assert _terminals(frames_off1)[0].get("outcome") == "success"
    assert _tokens(frames_off1) == ["RESP_2"]
    assert memory_env["calls"]["provider"] == 2

    # Mesmo estado off + mesma pergunta em conversa nova: cache exato quente.
    off2 = _payload(user, PERSONAL_QUERY, use_memory=False)
    frames_off2 = _run_ws(memory_env, [off2])[0]
    assert _terminals(frames_off2)[0].get("outcome") == "success"
    assert _tokens(frames_off2) == ["RESP_2"]
    assert memory_env["calls"]["provider"] == 2
    assert memory_env["calls"]["cache_hits"] == ["exact"]
    assert PERSONAL_FACT not in memory_env["calls"]["prompts"][1]
    assert PERSONAL_FACT not in memory_env["calls"]["prompts"][2]

    # E o caminho on continua com sua própria entrada quente.
    on2 = _payload(user, PERSONAL_QUERY, use_memory=True)
    frames_on2 = _run_ws(memory_env, [on2])[0]
    assert _terminals(frames_on2)[0].get("outcome") == "success"
    assert _tokens(frames_on2) == ["RESP_1"]
    assert memory_env["calls"]["provider"] == 2


# ── Fusion ───────────────────────────────────────────────────────────────────

def test_ws_fusion_memory_off_excludes_fact_and_passes_effective_flag(memory_env, monkeypatch):
    """Fusion recebe o histórico sem fato pessoal quando off e o flag efetivo."""
    seen = []

    class _Snapshot:
        is_valid = True

    async def _load_snapshot(_db):
        return _Snapshot()

    async def _fake_fusion(prompt, history, websocket, conversation_id, user_id=None, **kwargs):
        seen.append({"history": json.dumps(history, ensure_ascii=False), "kwargs": kwargs})
        await websocket.send_json({"type": "stream_end", "outcome": "success", "reason": "fake"})

    monkeypatch.setattr(chat_router, "load_fusion_runtime_snapshot", _load_snapshot)
    monkeypatch.setattr(chat_router, "executar_fusion", _fake_fusion)

    off = _payload(memory_env["user_id"], PERSONAL_QUERY, use_memory=False, fusion=True)
    frames = _run_ws(memory_env, [off])[0]
    assert _terminals(frames)[0].get("outcome") == "success"
    assert seen[0]["kwargs"]["use_memory"] is False
    assert PERSONAL_FACT not in seen[0]["history"]
    # Etapa 03 item 4: o Fusion recebe o snapshot de proveniência do turno;
    # desligado, nenhum fato pessoal é exibível.
    assert seen[0]["kwargs"]["memory_used"] == []
    assert seen[0]["kwargs"]["project_sources"] == []

    on = _payload(memory_env["user_id"], PERSONAL_QUERY, use_memory=True, fusion=True)
    frames = _run_ws(memory_env, [on])[0]
    assert _terminals(frames)[0].get("outcome") == "success"
    assert seen[1]["kwargs"]["use_memory"] is True
    assert PERSONAL_FACT in seen[1]["history"]
    assert any(
        PERSONAL_FACT in str(item.get("fact") or "")
        for item in seen[1]["kwargs"]["memory_used"]
    )


def test_fusion_exact_cache_payload_separates_memory_states():
    from types import SimpleNamespace

    from backend.fusion.orchestrator import _build_fusion_cache_payload

    snapshot = SimpleNamespace(
        judge_provider_id="p", judge_model_id="m", judge_system_prompt="sys", models=[],
    )
    kwargs = dict(
        prompt="oi", history=[{"role": "user", "content": "oi"}],
        snapshot=snapshot, active_project_id=None, fallback_requirements=None,
    )
    payload_on = _build_fusion_cache_payload(use_memory=True, **kwargs)
    payload_off = _build_fusion_cache_payload(use_memory=False, **kwargs)
    assert payload_on["use_memory"] is True
    assert payload_off["use_memory"] is False
    assert payload_on != payload_off


# ── extração posterior ───────────────────────────────────────────────────────

async def _seed_mixed_conversation(user_id: str, conversation_id: str):
    async with aiosqlite.connect(dbmod.DB_PATH) as db:
        await db.execute(
            "INSERT INTO users (id, username, password_hash, role) VALUES (?, ?, 'x', 'user') "
            "ON CONFLICT(id) DO NOTHING",
            (user_id, user_id),
        )
        await db.execute(
            "INSERT INTO conversations (id, user_id, title) VALUES (?, ?, 'Conversa Mista')",
            (conversation_id, user_id),
        )
        rows = [
            (f"{conversation_id}-off-u", "user", "SEGREDO_TURNO_OFF_USUARIO", 0),
            (f"{conversation_id}-off-a", "assistant", "SEGREDO_TURNO_OFF_RESPOSTA", 0),
            (f"{conversation_id}-on-u", "user", "FATO_TURNO_ON_USUARIO", 1),
            (f"{conversation_id}-on-a", "assistant", "FATO_TURNO_ON_RESPOSTA", 1),
        ]
        for msg_id, role, content, eligible in rows:
            await db.execute(
                """INSERT INTO messages (id, conversation_id, role, content, memory_eligible)
                   VALUES (?, ?, ?, ?, ?)""",
                (msg_id, conversation_id, role, content, eligible),
            )
        await db.commit()


@pytest.fixture
def extractor_env(monkeypatch):
    captured: list[list[dict]] = []

    class _FakeProvider:
        async def stream_chat(self, **kwargs):
            captured.append(list(kwargs.get("messages") or []))
            yield "[]"

    async def _enabled(_db):
        return True

    async def _provider(_db, _pid, _mid, _uid):
        return _FakeProvider(), "fake-extractor", "test"

    async def _alive(_db, _model):
        return False

    monkeypatch.setattr(mem_mod, "is_memory_extractor_enabled", _enabled)
    monkeypatch.setattr(mem_mod, "_get_extractor_provider_and_model", _provider)
    monkeypatch.setattr(mem_mod, "extractor_model_is_dead", _alive)
    return captured


@pytest.mark.asyncio
async def test_end_of_turn_extraction_skips_ineligible_messages(extractor_env):
    """Job do turno alvo: marcas de turno off nunca chegam ao extrator."""
    user_id = f"ext-{uuid.uuid4().hex[:8]}"
    conv_id = f"conv-{uuid.uuid4().hex[:8]}"
    await _seed_mixed_conversation(user_id, conv_id)

    outcome = await mem_mod.run_memory_extraction_for_turn(
        user_id, conv_id, "fake-extractor", "fake",
        target_message_id=f"{conv_id}-on-a",
    )
    assert outcome.status == "empty_ok"
    assert extractor_env, "extrator deveria ter sido chamado"
    prompt = extractor_env[0][1]["content"]
    assert "FATO_TURNO_ON_USUARIO" in prompt
    assert "FATO_TURNO_ON_RESPOSTA" in prompt
    assert "SEGREDO_TURNO_OFF_USUARIO" not in prompt
    assert "SEGREDO_TURNO_OFF_RESPOSTA" not in prompt


@pytest.mark.asyncio
async def test_idle_extraction_skips_ineligible_messages(extractor_env, monkeypatch):
    """Rotina de ociosas usa o mesmo filtro de elegibilidade."""
    user_id = f"ext-{uuid.uuid4().hex[:8]}"
    conv_id = f"conv-{uuid.uuid4().hex[:8]}"
    await _seed_mixed_conversation(user_id, conv_id)

    async def _fake_list(**kwargs):
        return [{
            "conversation_id": conv_id,
            "user_id": user_id,
            "model_id": "fake-extractor",
            "provider_id": "fake",
            "updated_at": "2026-01-01 00:00:00",
            "memory_extracted_at": None,
            "message_count": 4,
            "max_message_rowid": 4,
        }]

    monkeypatch.setattr(mem_mod, "list_idle_conversations_for_memory", _fake_list)
    processed = await mem_mod.process_idle_memory_extractions()
    assert processed == 1
    assert extractor_env
    prompt = extractor_env[-1][1]["content"]
    assert "FATO_TURNO_ON_USUARIO" in prompt
    assert "SEGREDO_TURNO_OFF_USUARIO" not in prompt
    assert "SEGREDO_TURNO_OFF_RESPOSTA" not in prompt


@pytest.mark.asyncio
async def test_later_turn_reigniting_memory_does_not_reprocess_off_messages(extractor_env):
    """Turno posterior com memória ligada: janela contém ids off, mas conteúdo não vaza."""
    user_id = f"ext-{uuid.uuid4().hex[:8]}"
    conv_id = f"conv-{uuid.uuid4().hex[:8]}"
    await _seed_mixed_conversation(user_id, conv_id)
    # Turno posterior religa a memória e vira o novo alvo da extração.
    async with aiosqlite.connect(dbmod.DB_PATH) as db:
        await db.execute(
            """INSERT INTO messages (id, conversation_id, role, content, memory_eligible)
               VALUES (?, ?, 'user', 'FATO_TURNO_POSTERIOR', 1),
                      (?, ?, 'assistant', 'RESPOSTA_TURNO_POSTERIOR', 1)""",
            (f"{conv_id}-later-u", conv_id, f"{conv_id}-later-a", conv_id),
        )
        await db.commit()

    outcome = await mem_mod.run_memory_extraction_for_turn(
        user_id, conv_id, "fake-extractor", "fake",
        target_message_id=f"{conv_id}-later-a",
    )
    assert outcome.status == "empty_ok"
    prompt = extractor_env[0][1]["content"]
    assert "FATO_TURNO_POSTERIOR" in prompt
    assert "RESPOSTA_TURNO_POSTERIOR" in prompt
    assert "SEGREDO_TURNO_OFF_USUARIO" not in prompt
    assert "SEGREDO_TURNO_OFF_RESPOSTA" not in prompt
    # Cursor avança até o alvo: não fica reavaliando o mesmo turno off.
    assert _sync_scalar(
        "SELECT memory_extracted_up_to_rowid FROM conversations WHERE id = ?", (conv_id,)
    ) == _sync_scalar("SELECT rowid FROM messages WHERE id = ?", (f"{conv_id}-later-a",))


# ── contexto/projetos ────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_memory_off_excludes_global_and_project_facts_but_on_keeps_isolation(monkeypatch):
    """off zera perfil/fatos; on mantém isolamento entre projetos."""
    user_id = f"ctx-{uuid.uuid4().hex[:8]}"
    db = await dbmod.get_db()
    try:
        await db.execute(
            "INSERT INTO users (id, username, password_hash, role) VALUES (?, ?, 'x', 'user')",
            (user_id, user_id),
        )
        await db.execute(
            "INSERT INTO projects (id, user_id, name, instructions) VALUES ('proj-a', ?, 'A', 'ctx A')",
            (user_id,),
        )
        await db.execute(
            "INSERT INTO projects (id, user_id, name, instructions) VALUES ('proj-b', ?, 'B', 'ctx B')",
            (user_id,),
        )
        await db.execute(
            "INSERT INTO conversations (id, user_id, title, project_id) VALUES ('conv-a', ?, 'A', 'proj-a')",
            (user_id,),
        )
        await db.execute(
            "INSERT INTO conversations (id, user_id, title, project_id) VALUES ('conv-b', ?, 'B', 'proj-b')",
            (user_id,),
        )
        await db.commit()
    finally:
        await db.close()

    monkeypatch.setattr(dbmod, "_try_embed_fact", lambda _text: None)
    fa = await dbmod.add_memory_fact(
        user_id, "tech", "FATO_EXCLUSIVO_PROJETO_A", "tech.a",
        source_conv_id="conv-a", scope="project", project_id="proj-a",
    )
    fb = await dbmod.add_memory_fact(
        user_id, "tech", "FATO_EXCLUSIVO_PROJETO_B", "tech.b",
        source_conv_id="conv-b", scope="project", project_id="proj-b",
    )
    fg = await dbmod.add_memory_fact(
        user_id, "preference", "FATO_GLOBAL_DO_USUARIO", "pref.g", scope="global",
    )
    async with aiosqlite.connect(dbmod.DB_PATH) as db:
        for fid in (fa, fb, fg):
            await db.execute("UPDATE user_memory SET is_pinned = 1 WHERE id = ?", (fid,))
        await db.commit()

    query = "Qual a decisão do projeto?"
    off_a = await ctx_mod.build_memory_context(
        {"id": user_id}, "conv-a", query, False, "ollama", "m",
        request_context=RequestContext(user_id=user_id, conversation_id="conv-a"),
        active_project_id="proj-a",
    )
    assert off_a == ("", "nomem")

    on_a = await ctx_mod.build_memory_context(
        {"id": user_id}, "conv-a", query, True, "ollama", "m",
        request_context=RequestContext(user_id=user_id, conversation_id="conv-a"),
        active_project_id="proj-a",
    )
    assert "FATO_EXCLUSIVO_PROJETO_A" in on_a[0]
    assert "FATO_GLOBAL_DO_USUARIO" in on_a[0]
    assert "FATO_EXCLUSIVO_PROJETO_B" not in on_a[0]
    assert "mem" not in on_a[1] and on_a[1] != "nomem"

    on_b = await ctx_mod.build_memory_context(
        {"id": user_id}, "conv-b", query, True, "ollama", "m",
        request_context=RequestContext(user_id=user_id, conversation_id="conv-b"),
        active_project_id="proj-b",
    )
    assert "FATO_EXCLUSIVO_PROJETO_B" in on_b[0]
    assert "FATO_EXCLUSIVO_PROJETO_A" not in on_b[0]
    assert on_a[1] != on_b[1]


class _NullWs:
    async def send_json(self, payload):  # noqa: ARG002 - sink silencioso
        return None


@pytest.mark.asyncio
async def test_memory_off_keeps_project_instructions_and_history(monkeypatch):
    """Com memória desligada o turno perde só perfil/fatos; projeto e histórico ficam."""
    monkeypatch.setattr(dbmod, "_try_embed_fact", lambda _text: None)
    user_id = f"ctx-{uuid.uuid4().hex[:8]}"
    project_id = f"proj-{uuid.uuid4().hex[:8]}"
    conv_id = f"conv-{uuid.uuid4().hex[:8]}"
    instruction_marker = "INSTRUCAO_PROJETO_PRESERVADA_SEM_MEMORIA"

    db = await dbmod.get_db()
    try:
        await db.execute(
            "INSERT INTO users (id, username, password_hash, role) VALUES (?, ?, 'x', 'user')",
            (user_id, user_id),
        )
        await db.execute(
            "INSERT INTO projects (id, user_id, name, instructions) VALUES (?, ?, 'P', ?)",
            (project_id, user_id, instruction_marker),
        )
        await db.execute(
            "INSERT INTO conversations (id, user_id, title, project_id) VALUES (?, ?, 'C', ?)",
            (conv_id, user_id, project_id),
        )
        await db.commit()
    finally:
        await db.close()

    fact_id = await dbmod.add_memory_fact(
        user_id, "tech", PERSONAL_FACT, "tech.framework", scope="global",
    )
    async with aiosqlite.connect(dbmod.DB_PATH) as raw:
        await raw.execute("UPDATE user_memory SET is_pinned = 1 WHERE id = ?", (fact_id,))
        await raw.commit()

    query = "Qual o padrão do projeto?"
    history = [
        {"role": "user", "content": "HISTORICO_DA_CONVERSA_PRESERVADO"},
        {"role": "assistant", "content": "RESPOSTA_ANTERIOR_PRESERVADA"},
    ]
    ctx = RequestContext(user_id=user_id, conversation_id=conv_id)
    off_mem = await ctx_mod.build_memory_context(
        {"id": user_id}, conv_id, query, False, "ollama", "m",
        request_context=ctx, active_project_id=project_id,
    )
    on_mem = await ctx_mod.build_memory_context(
        {"id": user_id}, conv_id, query, True, "ollama", "m",
        request_context=ctx, active_project_id=project_id,
    )

    db = await dbmod.get_db()
    try:
        _, system_off = await ctx_mod.resolve_project_context(
            db, _NullWs(), conv_id, project_id, {"id": user_id}, "m", "p",
            query, history, False, "BASE_SYSTEM", off_mem[0],
            request_context=ctx, resolved_project_id=project_id,
        )
        _, system_on = await ctx_mod.resolve_project_context(
            db, _NullWs(), conv_id, project_id, {"id": user_id}, "m", "p",
            query, history, False, "BASE_SYSTEM", on_mem[0],
            request_context=ctx, resolved_project_id=project_id,
        )
    finally:
        await db.close()

    # Projeto (dados autorizados) continua no contexto nos dois estados.
    assert instruction_marker in system_off
    assert instruction_marker in system_on
    # Memória pessoal só aparece com a memória ligada.
    assert PERSONAL_FACT not in system_off
    assert PERSONAL_FACT in system_on


@pytest.mark.asyncio
async def test_project_worker_skips_memory_off_turn_and_preserves_saved_chunk():
    """Turno off em projeto não é indexado nem apaga chunk elegível já salvo."""
    from backend.orchestration import background_jobs as bg_mod

    await dbmod.init_db()
    suffix = uuid.uuid4().hex[:8]
    user_id = f"projoff-{suffix}"
    project_id = f"proj-off-{suffix}"
    conv_id = f"conv-off-{suffix}"
    eligible_u = f"m-eligible-u-{suffix}"
    eligible_a = f"m-eligible-a-{suffix}"
    off_u = f"m-off-u-{suffix}"
    off_a = f"m-off-a-{suffix}"
    eligible_marker = f"ELIGIBLE_SAVED_{suffix}"
    off_marker = f"OFF_TURN_SECRET_{suffix}"

    db = await dbmod.get_db()
    try:
        await db.execute(
            "INSERT INTO users (id, username, password_hash, role) VALUES (?, ?, 'x', 'user')",
            (user_id, user_id),
        )
        await db.execute(
            "INSERT INTO projects (id, user_id, name, instructions) VALUES (?, ?, 'P', 'instruções')",
            (project_id, user_id),
        )
        await db.execute(
            "INSERT INTO conversations (id, user_id, title, project_id) VALUES (?, ?, 'C', ?)",
            (conv_id, user_id, project_id),
        )
        for mid, role, content, eligible, ts in (
            (eligible_u, "user", "Qual padrão salvo usar?", 1, "2026-01-01T00:00:00"),
            (eligible_a, "assistant", f"Decidimos usar {eligible_marker}.", 1, "2026-01-01T00:00:01"),
            (off_u, "user", "Qual segredo não deve ser aprendido?", 0, "2026-01-01T00:00:02"),
            (off_a, "assistant", f"Decidimos usar {off_marker}.", 0, "2026-01-01T00:00:03"),
        ):
            await db.execute(
                """INSERT INTO messages (id, conversation_id, role, content, created_at, memory_eligible, kind)
                   VALUES (?, ?, ?, ?, ?, ?, '')""",
                (mid, conv_id, role, content, ts, eligible),
            )
        await db.execute(
            """INSERT INTO chat_chunks (id, chat_session_id, project_id, chunk_text, role, user_message_id, assistant_message_id)
               VALUES (?, ?, ?, ?, 'turn', ?, ?)""",
            (f"chunk-eligible-{suffix}", conv_id, project_id, f"Pergunta: Qual padrão salvo usar?\nResposta: Decidimos usar {eligible_marker}.", eligible_u, eligible_a),
        )
        await db.execute(
            """INSERT INTO chat_chunks (id, chat_session_id, project_id, chunk_text, role, user_message_id, assistant_message_id)
               VALUES (?, ?, ?, ?, 'turn', ?, ?)""",
            (f"chunk-off-stale-{suffix}", conv_id, project_id, f"Pergunta: Qual segredo?\nResposta: {off_marker}", off_u, off_a),
        )
        job_id = await bg_mod.enqueue_background_job(
            db, job_type="project_turn_index", user_id=user_id, conversation_id=conv_id,
            project_id=project_id, user_message_id=off_u, assistant_message_id=off_a,
            request_id=f"req-off-{suffix}", commit=False,
        )
        assert job_id
        await db.execute(
            "UPDATE background_jobs SET status = 'running', lease_owner = 'test-worker', lease_expires_at = datetime('now', '+60 seconds') WHERE id = ?",
            (job_id,),
        )
        await db.commit()
    finally:
        await db.close()

    job = {
        "id": job_id,
        "lease_owner": "test-worker",
        "user_id": user_id,
        "conversation_id": conv_id,
        "project_id": project_id,
        "user_message_id": off_u,
        "assistant_message_id": off_a,
        "attempts": 0,
        "max_attempts": 3,
    }
    result = await bg_mod._execute_project_turn_index(job, str(dbmod.DB_PATH))

    assert result == "completed"
    assert _sync_scalar(
        "SELECT COUNT(*) FROM chat_chunks WHERE chat_session_id = ? AND user_message_id = ?",
        (conv_id, off_u),
    ) == 0
    assert _sync_scalar(
        "SELECT COUNT(*) FROM chat_chunks WHERE chat_session_id = ? AND user_message_id = ?",
        (conv_id, eligible_u),
    ) == 1


@pytest.mark.asyncio
async def test_project_repair_synthesis_and_retrieval_exclude_memory_off_turns(monkeypatch):
    """Repair/síntese/recuperação do projeto ignoram turnos com memória desligada."""
    import struct

    from backend.projects import indexer as idx_mod
    from backend.projects import memory_job as mjob_mod
    from backend.projects import vector_store as vec_mod
    from backend.projects.history_retrieval import search_chat_messages_fallback

    await dbmod.init_db()
    blob = struct.pack("<3f", 1.0, 0.0, 0.0)
    monkeypatch.setattr(idx_mod, "embed_texts_async", AsyncMock(return_value=[blob]))

    suffix = uuid.uuid4().hex[:8]
    user_id = f"projrep-{suffix}"
    project_id = f"proj-repair-{suffix}"
    conv_id = f"conv-repair-{suffix}"
    eligible_u = f"m-rep-eligible-u-{suffix}"
    eligible_a = f"m-rep-eligible-a-{suffix}"
    off_u = f"m-rep-off-u-{suffix}"
    off_a = f"m-rep-off-a-{suffix}"
    eligible_marker = f"ELIGIBLE_REPAIR_{suffix}"
    off_marker = f"OFF_REPAIR_SECRET_{suffix}"

    db = await dbmod.get_db()
    try:
        await db.execute(
            "INSERT INTO users (id, username, password_hash, role) VALUES (?, ?, 'x', 'user')",
            (user_id, user_id),
        )
        await db.execute(
            "INSERT INTO projects (id, user_id, name, instructions) VALUES (?, ?, 'P', 'instruções')",
            (project_id, user_id),
        )
        await db.execute(
            "INSERT INTO conversations (id, user_id, title, project_id) VALUES (?, ?, 'C', ?)",
            (conv_id, user_id, project_id),
        )
        for mid, role, content, eligible, ts in (
            (eligible_u, "user", f"Qual padrão {eligible_marker} usar?", 1, "2026-01-01T00:00:00"),
            (eligible_a, "assistant", f"Decidimos usar {eligible_marker} como padrão.", 1, "2026-01-01T00:00:01"),
            (off_u, "user", f"Qual segredo {off_marker} guardar?", 0, "2026-01-01T00:00:02"),
            (off_a, "assistant", f"Decidimos usar {off_marker} como padrão secreto.", 0, "2026-01-01T00:00:03"),
        ):
            await db.execute(
                """INSERT INTO messages (id, conversation_id, role, content, created_at, memory_eligible, kind)
                   VALUES (?, ?, ?, ?, ?, ?, '')""",
                (mid, conv_id, role, content, ts, eligible),
            )
        await db.execute(
            """INSERT INTO chat_chunks (id, chat_session_id, project_id, chunk_text, role, embedding, user_message_id, assistant_message_id)
               VALUES (?, ?, ?, ?, 'turn', ?, ?, ?)""",
            (f"chunk-rep-off-{suffix}", conv_id, project_id, f"Pergunta: {off_marker}\nResposta: {off_marker}", blob, off_u, off_a),
        )
        await db.commit()
    finally:
        await db.close()

    repaired = await idx_mod.repair_project_chat_index(project_id, db_path=str(dbmod.DB_PATH))
    assert repaired["ok"] is True
    assert repaired["skipped_ineligible"] == 1
    assert _sync_scalar(
        "SELECT COUNT(*) FROM chat_chunks WHERE chat_session_id = ? AND user_message_id = ?",
        (conv_id, off_u),
    ) == 0
    assert int(_sync_scalar(
        "SELECT COUNT(*) FROM chat_chunks WHERE chat_session_id = ? AND user_message_id = ?",
        (conv_id, eligible_u),
    ) or 0) >= 1

    recent_texts = "\n".join(str(c.get("chunk_text") or "") for c in await mjob_mod.get_recent_chat_chunks(project_id, limit=10))
    assert eligible_marker in recent_texts
    assert off_marker not in recent_texts

    # Chunk derivado de turno off (pré-correção) continua fora da recuperação vetorial.
    async with aiosqlite.connect(dbmod.DB_PATH) as db:
        await db.execute(
            """INSERT INTO chat_chunks (id, chat_session_id, project_id, chunk_text, role, embedding, user_message_id, assistant_message_id)
               VALUES (?, ?, ?, ?, 'turn', ?, ?, ?)""",
            (f"chunk-rep-off-retrieval-{suffix}", conv_id, project_id, f"Pergunta: {off_marker}\nResposta: {off_marker}", blob, off_u, off_a),
        )
        await db.commit()

    off_hits = await vec_mod.search_chat_chunks(
        project_id, off_marker, user_id=user_id, query_blob=blob, threshold=0.0,
    )
    assert off_marker not in "\n".join(str(h.get("chunk_text") or "") for h in off_hits)
    eligible_hits = await vec_mod.search_chat_chunks(
        project_id, eligible_marker, user_id=user_id, query_blob=blob, threshold=0.0,
    )
    assert eligible_marker in "\n".join(str(h.get("chunk_text") or "") for h in eligible_hits)

    off_fallback = await search_chat_messages_fallback(project_id, off_marker, user_id)
    assert off_marker not in "\n".join(str(h.get("chunk_text") or "") for h in off_fallback)
    eligible_fallback = await search_chat_messages_fallback(project_id, eligible_marker, user_id)
    assert eligible_marker in "\n".join(str(h.get("chunk_text") or "") for h in eligible_fallback)

    summary = await mjob_mod.maybe_synthesize_project_memory(project_id, force=True)
    assert summary
    assert eligible_marker in summary
    assert off_marker not in summary


# ── caminhos de gravação que ainda perdiam a escolha efetiva ─────────────────

class _FakeWs:
    def __init__(self):
        self.sent: list[dict] = []

    async def send_json(self, payload):
        self.sent.append(payload)


async def _seed_conversation(user_id: str, conversation_id: str, title: str = "Conversa") -> None:
    # Garante o esquema mesmo rodando um teste isolado (init_db é idempotente).
    await dbmod.init_db()
    async with aiosqlite.connect(dbmod.DB_PATH) as db:
        await db.execute(
            "INSERT INTO users (id, username, password_hash, role) VALUES (?, ?, 'x', 'user') "
            "ON CONFLICT(id) DO NOTHING",
            (user_id, user_id),
        )
        await db.execute(
            "INSERT INTO conversations (id, user_id, title) VALUES (?, ?, ?)",
            (conversation_id, user_id, title),
        )
        await db.commit()


async def _extractor_prompt(env, user_id: str, conversation_id: str, target: str) -> str:
    outcome = await mem_mod.run_memory_extraction_for_turn(
        user_id, conversation_id, "fake-extractor", "fake", target_message_id=target,
    )
    assert outcome.status == "empty_ok", outcome
    assert env, "extrator deveria ter sido chamado"
    return env[-1][1]["content"]


@pytest.mark.asyncio
async def test_image_placeholder_nasce_inelegivel_e_update_do_worker_nao_libera(
    extractor_env, monkeypatch,
):
    """Placeholder de imagem off fica inelegível; o UPDATE do worker não o libera."""
    from types import SimpleNamespace

    user_id = f"img-{uuid.uuid4().hex[:8]}"
    conv_id = str(uuid.uuid4())
    await _seed_conversation(user_id, conv_id)

    async def _fake_insert_image_task(db, **kwargs):  # noqa: ARG001
        return "img_task_fake"

    monkeypatch.setattr("backend.image_gen.queue.insert_image_task", _fake_insert_image_task)
    monkeypatch.setattr("backend.image_gen.worker.notify_new_task", lambda: None)

    db = await dbmod.get_db()
    try:
        placeholder_id, queued = await chat_router._queue_turn_image(
            _FakeWs(), db, conv_id, user_id, "PROMPT_IMAGEM_OFF",
            SimpleNamespace(model_id="fake/img", provider_id="fake"), None,
            memory_eligible=0,
        )
        await db.commit()
    finally:
        await db.close()

    assert queued is True
    assert _sync_scalar("SELECT memory_eligible FROM messages WHERE id = ?", (placeholder_id,)) == 0

    # Worker grava o erro/falha apenas no content, mantendo a linha como está.
    async with aiosqlite.connect(dbmod.DB_PATH) as raw:
        await raw.execute(
            "UPDATE messages SET content = ? WHERE id = ?", ("ERRO_IMAGEM_OFF", placeholder_id)
        )
        await raw.execute(
            """INSERT INTO messages (id, conversation_id, role, content)
               VALUES (?, ?, 'user', 'FATO_TURNO_ON_IMAGEM'), (?, ?, 'assistant', 'RESPOSTA_TURNO_ON_IMAGEM')""",
            (f"{conv_id}-on-u", conv_id, f"{conv_id}-on-a", conv_id),
        )
        await raw.commit()

    prompt = await _extractor_prompt(extractor_env, user_id, conv_id, f"{conv_id}-on-a")
    assert "FATO_TURNO_ON_IMAGEM" in prompt
    assert "ERRO_IMAGEM_OFF" not in prompt
    assert "PROMPT_IMAGEM_OFF" not in prompt


@pytest.mark.asyncio
async def test_image_placeholder_com_memoria_ligada_entra_no_extrator(extractor_env, monkeypatch):
    """Controle: com memória ligada o placeholder de imagem é conteúdo extraível."""
    from types import SimpleNamespace

    user_id = f"img-{uuid.uuid4().hex[:8]}"
    conv_id = str(uuid.uuid4())
    await _seed_conversation(user_id, conv_id)

    async def _fake_insert_image_task(db, **kwargs):  # noqa: ARG001
        return "img_task_fake"

    monkeypatch.setattr("backend.image_gen.queue.insert_image_task", _fake_insert_image_task)
    monkeypatch.setattr("backend.image_gen.worker.notify_new_task", lambda: None)

    db = await dbmod.get_db()
    try:
        placeholder_id, _ = await chat_router._queue_turn_image(
            _FakeWs(), db, conv_id, user_id, "PROMPT_IMAGEM_ON",
            SimpleNamespace(model_id="fake/img", provider_id="fake"), None,
            memory_eligible=1,
        )
        await db.commit()
    finally:
        await db.close()

    assert _sync_scalar("SELECT memory_eligible FROM messages WHERE id = ?", (placeholder_id,)) == 1
    # O conteúdo persistido do placeholder é "Gerando imagem…" (o prompt vive na
    # fila de geração, não na mensagem); o controle é a linha entrar no extrator.
    async with aiosqlite.connect(dbmod.DB_PATH) as raw:
        await raw.execute(
            "UPDATE messages SET content = ? WHERE id = ?", ("PLACEHOLDER_IMAGEM_ON", placeholder_id)
        )
        await raw.commit()
    prompt = await _extractor_prompt(extractor_env, user_id, conv_id, placeholder_id)
    assert "PLACEHOLDER_IMAGEM_ON" in prompt


@pytest.mark.asyncio
async def test_mensagem_de_erro_do_provedor_preserva_inelegivel():
    """send_and_persist_error grava a escolha efetiva do turno."""
    from backend.orchestration.resolve_request import send_and_persist_error

    user_id = f"err-{uuid.uuid4().hex[:8]}"
    off_conv = str(uuid.uuid4())
    on_conv = str(uuid.uuid4())
    await _seed_conversation(user_id, off_conv)
    await _seed_conversation(user_id, on_conv)

    db = await dbmod.get_db()
    try:
        await send_and_persist_error(
            _FakeWs(), db, off_conv, "falha sintética", [], "m", "p",
            turn_id="t-off", memory_eligible=0,
        )
        await send_and_persist_error(
            _FakeWs(), db, on_conv, "falha sintética", [], "m", "p",
            turn_id="t-on", memory_eligible=1,
        )
        await db.commit()
    finally:
        await db.close()

    assert _sync_scalar(
        "SELECT memory_eligible FROM messages WHERE conversation_id = ? AND kind = 'error'",
        (off_conv,),
    ) == 0
    assert _sync_scalar(
        "SELECT memory_eligible FROM messages WHERE conversation_id = ? AND kind = 'error'",
        (on_conv,),
    ) == 1


@pytest.mark.asyncio
async def test_fallback_minimo_do_chat_preserva_inelegivel(tmp_path):
    """Esquema com a coluna de memória e sem colunas opcionais: INSERT mínimo grava 0."""
    from backend.orchestration.persist_turn import save_assistant_message

    db_path = tmp_path / "legacy_min_insert.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE messages (
            id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL, role TEXT NOT NULL,
            content TEXT NOT NULL, model_id TEXT, provider TEXT,
            relay_used INTEGER DEFAULT 0, relay_model TEXT, kind TEXT,
            memory_eligible INTEGER DEFAULT 1
        );
        CREATE TABLE conversations (
            id TEXT PRIMARY KEY, model_id TEXT, provider_id TEXT, updated_at TEXT
        );
        INSERT INTO conversations(id) VALUES ('c-legacy');
        """
    )
    conn.commit()
    conn.close()

    async with aiosqlite.connect(db_path) as db:
        await save_assistant_message(
            db, "c-legacy", "RESPOSTA_LEGADA_OFF", "m", "p",
            memory_eligible=0, commit=False,
        )
        await db.commit()

    check = sqlite3.connect(db_path)
    try:
        value = check.execute(
            "SELECT memory_eligible FROM messages WHERE conversation_id = 'c-legacy'"
        ).fetchone()[0]
    finally:
        check.close()
    assert value == 0


class _RejectMemoryInsertDb:
    """Proxy que rejeita qualquer INSERT de mensagem que carregue ``memory_eligible``.

    Simula o banco recusando a gravação segura (ex.: esquema sem a coluna de
    memória) para provar que nenhuma linha auxiliar cai no padrão elegível.
    """

    def __init__(self, db):
        self._db = db

    def __getattr__(self, name):
        return getattr(self._db, name)

    async def execute(self, sql, params=()):
        if "INSERT INTO messages" in sql and "memory_eligible" in sql:
            raise sqlite3.OperationalError("simulado: gravação segura rejeitada")
        return await self._db.execute(sql, params)


@pytest.mark.asyncio
async def test_gravacao_segura_rejeitada_nao_persiste_auxiliar_elegivel(extractor_env):
    """Sem gravação segura, a auxiliar não existe — logo não vaza para o extrator."""
    from backend.orchestration.persist_turn import save_assistant_message
    from backend.orchestration.resolve_request import send_and_persist_error

    user_id = f"rej-{uuid.uuid4().hex[:8]}"
    conv_id = str(uuid.uuid4())
    await _seed_conversation(user_id, conv_id)
    off_marker = "MARCADOR_AUXILIAR_OFF_REJEITADO"

    raw_db = await dbmod.get_db()
    try:
        # API direta: rejeitada a gravação segura, a exceção sobe (sem linha elegível).
        with pytest.raises(Exception):
            await save_assistant_message(
                _RejectMemoryInsertDb(raw_db), conv_id, f"{off_marker}_DIRETO", "m", "p",
                memory_eligible=0, commit=False,
            )
        # Caminho auxiliar real (erro do provedor): tratamento existente engole a falha.
        await send_and_persist_error(
            _FakeWs(), _RejectMemoryInsertDb(raw_db), conv_id, off_marker, [], "m", "p",
            turn_id="t-rej", memory_eligible=0,
        )
    finally:
        await raw_db.close()

    assert _sync_scalar(
        "SELECT COUNT(*) FROM messages WHERE content LIKE ?", (f"%{off_marker}%",)
    ) == 0

    # Turno posterior religa a memória: só o conteúdo ligado chega ao extrator.
    async with aiosqlite.connect(dbmod.DB_PATH) as db:
        await db.execute(
            """INSERT INTO messages (id, conversation_id, role, content, memory_eligible)
               VALUES (?, ?, 'user', 'CONTROLE_TURNO_ON_REJEICAO', 1),
                      (?, ?, 'assistant', 'CONTROLE_RESPOSTA_ON_REJEICAO', 1)""",
            (f"{conv_id}-on-u", conv_id, f"{conv_id}-on-a", conv_id),
        )
        await db.commit()

    prompt = await _extractor_prompt(extractor_env, user_id, conv_id, f"{conv_id}-on-a")
    assert "CONTROLE_TURNO_ON_REJEICAO" in prompt
    assert off_marker not in prompt


@pytest.mark.asyncio
async def test_fallback_do_fusion_preserva_inelegivel(tmp_path):
    """Degrau mínimo do Fusion grava conteúdo + memory_eligible na mesma operação."""
    from backend.fusion.orchestrator import _persist_fusion_assistant_message

    db_path = tmp_path / "legacy_fusion.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE messages (
            id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL, role TEXT NOT NULL,
            content TEXT NOT NULL, model_id TEXT,
            memory_eligible INTEGER DEFAULT 1
        );
        """
    )
    conn.commit()
    conn.close()

    async with aiosqlite.connect(db_path) as db:
        await _persist_fusion_assistant_message(
            db,
            assistant_msg_id="a-off",
            conversation_id="c-fusion",
            full_response="RESPOSTA_FUSION_OFF",
            judge_model_id="m",
            judge_provider_id="p",
            fusion_metadata_json="{}",
            turn_status="completed",
            use_memory=False,
        )
        await _persist_fusion_assistant_message(
            db,
            assistant_msg_id="a-on",
            conversation_id="c-fusion",
            full_response="RESPOSTA_FUSION_ON",
            judge_model_id="m",
            judge_provider_id="p",
            fusion_metadata_json="{}",
            turn_status="completed",
            use_memory=True,
        )
        await db.commit()

    check = sqlite3.connect(db_path)
    try:
        values = dict(check.execute("SELECT id, memory_eligible FROM messages").fetchall())
    finally:
        check.close()
    assert values["a-off"] == 0
    assert values["a-on"] == 1


@pytest.mark.asyncio
async def test_fusion_rejeitada_nao_persiste_linha_elegivel(tmp_path):
    """Banco recusa a gravação segura do Fusion: nada é gravado como elegível."""
    from backend.fusion.orchestrator import _persist_fusion_assistant_message

    db_path = tmp_path / "fusion_rejeitada.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE messages (
            id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL, role TEXT NOT NULL,
            content TEXT NOT NULL, model_id TEXT, memory_eligible INTEGER DEFAULT 1
        );
        """
    )
    conn.commit()
    conn.close()

    async with aiosqlite.connect(db_path) as db:
        with pytest.raises(sqlite3.OperationalError):
            await _persist_fusion_assistant_message(
                _RejectMemoryInsertDb(db),
                assistant_msg_id="a-off-rej",
                conversation_id="c-fusion",
                full_response="FUSION_OFF_REJEITADO",
                judge_model_id="m",
                judge_provider_id="p",
                fusion_metadata_json="{}",
                turn_status="completed",
                use_memory=False,
            )
        # Controle: com memória ligada a mesma gravação segura é aceita.
        await _persist_fusion_assistant_message(
            db,
            assistant_msg_id="a-on",
            conversation_id="c-fusion",
            full_response="FUSION_ON_CONTROLE",
            judge_model_id="m",
            judge_provider_id="p",
            fusion_metadata_json="{}",
            turn_status="completed",
            use_memory=True,
        )
        await db.commit()

    check = sqlite3.connect(db_path)
    try:
        rows = dict(check.execute("SELECT id, memory_eligible FROM messages").fetchall())
    finally:
        check.close()
    assert "a-off-rej" not in rows
    assert rows["a-on"] == 1


@pytest.mark.asyncio
async def test_fusion_rejeitada_auxiliar_fora_do_extrator(extractor_env):
    """Fusion off sem gravação segura: nada persiste; o controle on chega ao extrator."""
    from backend.fusion.orchestrator import _persist_fusion_assistant_message

    user_id = f"fus-{uuid.uuid4().hex[:8]}"
    conv_id = str(uuid.uuid4())
    await _seed_conversation(user_id, conv_id)
    off_marker = "MARCADOR_FUSION_OFF_REJEITADO"

    raw_db = await dbmod.get_db()
    try:
        # A auxiliar do Fusion não tem chat_turn_state: se a gravação segura
        # falhasse e a linha caísse como elegível, o marcador vazaria abaixo.
        with pytest.raises(Exception):
            await _persist_fusion_assistant_message(
                _RejectMemoryInsertDb(raw_db),
                assistant_msg_id=f"{conv_id}-fus-off",
                conversation_id=conv_id,
                full_response=off_marker,
                judge_model_id="m",
                judge_provider_id="p",
                fusion_metadata_json="{}",
                turn_status="completed",
                use_memory=False,
            )
    finally:
        await raw_db.close()

    assert _sync_scalar(
        "SELECT COUNT(*) FROM messages WHERE content LIKE ?", (f"%{off_marker}%",)
    ) == 0

    # Turno posterior religa a memória: só o conteúdo ligado chega ao extrator.
    async with aiosqlite.connect(dbmod.DB_PATH) as db:
        await db.execute(
            """INSERT INTO messages (id, conversation_id, role, content, memory_eligible)
               VALUES (?, ?, 'user', 'CONTROLE_TURNO_ON_FUSION', 1),
                      (?, ?, 'assistant', 'CONTROLE_RESPOSTA_ON_FUSION', 1)""",
            (f"{conv_id}-on-u", conv_id, f"{conv_id}-on-a", conv_id),
        )
        await db.commit()

    prompt = await _extractor_prompt(extractor_env, user_id, conv_id, f"{conv_id}-on-a")
    assert "CONTROLE_TURNO_ON_FUSION" in prompt
    assert "CONTROLE_RESPOSTA_ON_FUSION" in prompt
    assert off_marker not in prompt


@pytest.mark.asyncio
async def test_fusion_persiste_proveniencia_do_contexto(tmp_path):
    """Etapa 03 item 4: Fusion grava memory_used/project_sources da resposta."""
    from backend.fusion.orchestrator import _persist_fusion_assistant_message

    db_path = tmp_path / "fusion_provenance.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE messages (
            id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL, role TEXT NOT NULL,
            content TEXT NOT NULL, model_id TEXT, provider TEXT,
            fusion_metadata TEXT, turn_status TEXT,
            memory_used_json TEXT, project_sources_json TEXT,
            memory_eligible INTEGER DEFAULT 1
        );
        """
    )
    conn.commit()
    conn.close()

    memory_used = [{"id": "f1", "fact": "Prefere tabelas", "scope": "global", "version": 2}]
    project_sources = [{"id": "file:arq1", "kind": "file", "title": "doc.txt"}]
    async with aiosqlite.connect(db_path) as db:
        await _persist_fusion_assistant_message(
            db,
            assistant_msg_id="a-prov-on",
            conversation_id="c-fusion",
            full_response="RESPOSTA_COM_FONTES",
            judge_model_id="m",
            judge_provider_id="p",
            fusion_metadata_json="{}",
            turn_status="completed",
            use_memory=True,
            memory_used_json=json.dumps(memory_used, ensure_ascii=False),
            project_sources_json=json.dumps(project_sources, ensure_ascii=False),
        )
        await _persist_fusion_assistant_message(
            db,
            assistant_msg_id="a-prov-off",
            conversation_id="c-fusion",
            full_response="RESPOSTA_SEM_MEMORIA",
            judge_model_id="m",
            judge_provider_id="p",
            fusion_metadata_json="{}",
            turn_status="completed",
            use_memory=False,
            memory_used_json=None,
            project_sources_json=json.dumps(project_sources, ensure_ascii=False),
        )
        await db.commit()

    check = sqlite3.connect(db_path)
    try:
        rows = {
            r[0]: r[1:]
            for r in check.execute(
                "SELECT id, memory_eligible, memory_used_json, project_sources_json FROM messages"
            )
        }
    finally:
        check.close()
    assert rows["a-prov-on"][0] == 1
    assert json.loads(rows["a-prov-on"][1]) == memory_used
    assert json.loads(rows["a-prov-on"][2]) == project_sources
    # Turno off: sem proveniência de memória pessoal, mas a fonte do projeto
    # autorizado continua registrada.
    assert rows["a-prov-off"][0] == 0
    assert rows["a-prov-off"][1] is None
    assert json.loads(rows["a-prov-off"][2]) == project_sources


@pytest.mark.asyncio
async def test_historico_revalida_acesso_e_escopo_das_fontes():
    """Etapa 03 item 4: mensagens antigas não exibem fonte revogada/movida."""
    from backend.routers.conversations import get_conversation

    await dbmod.init_db()
    suffix = uuid.uuid4().hex[:8]
    owner = f"hist-owner-{suffix}"
    stranger = f"hist-stranger-{suffix}"
    proj_owner = f"hist-proj-owner-{suffix}"
    proj_other = f"hist-proj-other-{suffix}"
    proj_stranger = f"hist-proj-stranger-{suffix}"
    conv_main = f"hist-conv-main-{suffix}"
    conv_source = f"hist-conv-source-{suffix}"
    conv_other = f"hist-conv-other-{suffix}"
    conv_stranger = f"hist-conv-stranger-{suffix}"
    src_msg_ok = f"hist-msg-ok-{suffix}"
    asst_msg = f"hist-asst-{suffix}"

    memory_snapshot = [
        {"id": f"fact-ok-{suffix}", "fact": "FATO_OK", "scope": "global", "project_id": None, "source_conv_id": conv_source, "version": 1},
        {"id": f"fact-deleted-{suffix}", "fact": "FATO_APAGADO", "scope": "global", "project_id": None, "source_conv_id": conv_main, "version": 1},
        {"id": f"fact-other-user-{suffix}", "fact": "FATO_DE_OUTRO_USUARIO", "scope": "global", "project_id": None, "source_conv_id": conv_main, "version": 1},
        {"id": f"fact-proj-ok-{suffix}", "fact": "FATO_PROJETO_OK", "scope": "project", "project_id": proj_owner, "source_conv_id": conv_main, "version": 1},
        {"id": f"fact-proj-wrong-{suffix}", "fact": "FATO_OUTRO_PROJETO", "scope": "project", "project_id": proj_other, "source_conv_id": conv_main, "version": 1},
        {"id": f"fact-moved-{suffix}", "fact": "FATO_MOVIDO", "scope": "global", "project_id": None, "source_conv_id": conv_main, "version": 1},
        {"id": f"fact-sourcegone-{suffix}", "fact": "FATO_SEM_ORIGEM", "scope": "global", "project_id": None, "source_conv_id": f"hist-conv-missing-{suffix}", "version": 1},
    ]
    project_snapshot = [
        {"id": f"file:file-ok-{suffix}", "kind": "file", "title": "ok.txt", "file_id": f"file-ok-{suffix}", "snippet": "OK"},
        {"id": f"file:file-otheruser-{suffix}", "kind": "file", "title": "segredo.txt", "file_id": f"file-otheruser-{suffix}", "snippet": "SEGREDO"},
        {"id": f"file:file-otherproj-{suffix}", "kind": "file", "title": "outro.txt", "file_id": f"file-otherproj-{suffix}", "snippet": "OUTRO_PROJETO"},
        {"id": f"file:file-missing-{suffix}", "kind": "file", "title": "gone.txt", "file_id": f"file-missing-{suffix}", "snippet": "GONE"},
        {"id": f"chat:{src_msg_ok}", "kind": "chat", "title": "Fonte OK", "conversation_id": conv_source, "message_id": src_msg_ok, "snippet": "PERGUNTA_OK"},
        {"id": f"chat:hist-msg-otherproj-{suffix}", "kind": "chat", "title": "Outro projeto", "conversation_id": conv_other, "message_id": f"hist-msg-otherproj-{suffix}", "snippet": "OUTRO_PROJ_CHAT"},
        {"id": f"chat:hist-msg-stranger-{suffix}", "kind": "chat", "title": "De terceiro", "conversation_id": conv_stranger, "message_id": f"hist-msg-stranger-{suffix}", "snippet": "SEGREDO_CHAT"},
        {"id": f"chat:hist-msg-deleted-{suffix}", "kind": "chat", "title": "Apagada", "conversation_id": conv_source, "message_id": f"hist-msg-deleted-{suffix}", "snippet": "APAGADA"},
    ]

    db = await dbmod.get_db()
    try:
        for uid in (owner, stranger):
            await db.execute(
                "INSERT INTO users (id, username, password_hash, role) VALUES (?, ?, 'x', 'user')",
                (uid, uid),
            )
        for pid, puid, pname in (
            (proj_owner, owner, "Dono"),
            (proj_other, owner, "Outro do dono"),
            (proj_stranger, stranger, "De terceiro"),
        ):
            await db.execute(
                "INSERT INTO projects (id, user_id, name) VALUES (?, ?, ?)",
                (pid, puid, pname),
            )
        for cid, cuid, cpid in (
            (conv_main, owner, proj_owner),
            (conv_source, owner, proj_owner),
            (conv_other, owner, proj_other),
            (conv_stranger, stranger, proj_stranger),
        ):
            await db.execute(
                "INSERT INTO conversations (id, user_id, title, project_id) VALUES (?, ?, 'C', ?)",
                (cid, cuid, cpid),
            )
        await db.execute(
            "INSERT INTO messages (id, conversation_id, role, content, kind) VALUES (?, ?, 'user', 'PERGUNTA_OK', '')",
            (src_msg_ok, conv_source),
        )
        fact_rows = [
            (f"fact-ok-{suffix}", owner, "FATO_OK", "global", None, 1, "active", conv_source),
            (f"fact-deleted-{suffix}", owner, "FATO_APAGADO", "global", None, 0, "archived", conv_main),
            (f"fact-other-user-{suffix}", stranger, "FATO_DE_OUTRO_USUARIO", "global", None, 1, "active", conv_main),
            (f"fact-proj-ok-{suffix}", owner, "FATO_PROJETO_OK", "project", proj_owner, 1, "active", conv_main),
            (f"fact-proj-wrong-{suffix}", owner, "FATO_OUTRO_PROJETO", "project", proj_other, 1, "active", conv_main),
            (f"fact-moved-{suffix}", owner, "FATO_MOVIDO", "project", proj_other, 1, "active", conv_main),
            (f"fact-sourcegone-{suffix}", owner, "FATO_SEM_ORIGEM", "global", None, 1, "active", conv_main),
        ]
        for fid, fuid, ftext, fscope, fpid, factual, fstatus, fconv in fact_rows:
            await db.execute(
                """INSERT INTO user_memory (id, user_id, category, fact, fact_key, scope, project_id, is_active, status, version, source_conv_id)
                   VALUES (?, ?, 'preference', ?, 'k', ?, ?, ?, ?, 1, ?)""",
                (fid, fuid, ftext, fscope, fpid, factual, fstatus, fconv),
            )
        for file_id, file_pid, fname in (
            (f"file-ok-{suffix}", proj_owner, "ok.txt"),
            (f"file-otheruser-{suffix}", proj_stranger, "segredo.txt"),
            (f"file-otherproj-{suffix}", proj_other, "outro.txt"),
        ):
            await db.execute(
                "INSERT INTO project_files (id, project_id, filename, index_status) VALUES (?, ?, ?, 'ready')",
                (file_id, file_pid, fname),
            )
        await db.execute(
            """INSERT INTO messages (id, conversation_id, role, content, kind, memory_used_json, project_sources_json)
               VALUES (?, ?, 'assistant', 'RESPOSTA_HISTORICO', '', ?, ?)""",
            (
                asst_msg,
                conv_main,
                json.dumps(memory_snapshot, ensure_ascii=False),
                json.dumps(project_snapshot, ensure_ascii=False),
            ),
        )
        await db.commit()
    finally:
        await db.close()

    detail = await get_conversation(conv_main, current_user={"id": owner, "role": "user"})
    asst = next(m for m in detail["messages"] if m["id"] == asst_msg)
    mem_ids = [m.get("id") for m in asst["memory_used"] or []]
    assert f"fact-ok-{suffix}" in mem_ids
    assert f"fact-proj-ok-{suffix}" in mem_ids
    assert f"fact-other-user-{suffix}" not in mem_ids
    assert f"fact-proj-wrong-{suffix}" not in mem_ids
    assert f"fact-moved-{suffix}" not in mem_ids
    by_id = {m.get("id"): m for m in asst["memory_used"] or []}
    assert by_id[f"fact-deleted-{suffix}"].get("revision_removed") is True
    assert by_id[f"fact-sourcegone-{suffix}"].get("source_available") is False
    assert by_id[f"fact-ok-{suffix}"].get("revision_removed") is not True

    src_ids = [s.get("id") for s in asst["project_sources"] or []]
    assert f"file:file-ok-{suffix}" in src_ids
    assert f"chat:{src_msg_ok}" in src_ids
    assert f"file:file-otheruser-{suffix}" not in src_ids
    assert f"file:file-otherproj-{suffix}" not in src_ids
    assert f"chat:hist-msg-stranger-{suffix}" not in src_ids
    assert f"chat:hist-msg-otherproj-{suffix}" not in src_ids
    assert f"chat:hist-msg-deleted-{suffix}" not in src_ids
    src_by_id = {s.get("id"): s for s in asst["project_sources"] or []}
    assert src_by_id[f"file:file-missing-{suffix}"].get("revision_removed") is True


@pytest.mark.asyncio
async def test_extracao_exclui_pelo_turno_mesmo_sem_a_coluna(extractor_env):
    """Garantia de leitura: turno registrado com memory_enabled=0 basta para excluir."""
    user_id = f"ext-{uuid.uuid4().hex[:8]}"
    conv_id = str(uuid.uuid4())
    await _seed_conversation(user_id, conv_id)

    async with aiosqlite.connect(dbmod.DB_PATH) as db:
        rows = [
            ("ts-off", "req-off", f"{conv_id}-off-u", f"{conv_id}-off-a", 0),
            ("ts-ctl", "req-ctl", f"{conv_id}-ctl-u", f"{conv_id}-ctl-a", 1),
        ]
        for ts_id, req_id, user_msg_id, assistant_msg_id, memory_enabled in rows:
            await db.execute(
                """INSERT INTO chat_turn_state
                       (id, user_id, request_id, conversation_id, user_message_id,
                        assistant_message_id, status, memory_enabled)
                   VALUES (?, ?, ?, ?, ?, ?, 'completed', ?)""",
                (ts_id, user_id, req_id, conv_id, user_msg_id, assistant_msg_id, memory_enabled),
            )
        # memory_eligible=1 em todas as linhas: simula a coluna perdida/ausente.
        messages = [
            (f"{conv_id}-off-u", "user", "SEGREDO_TURNO_OFF_POR_TURNO"),
            (f"{conv_id}-off-a", "assistant", "SEGREDO_RESPOSTA_OFF_POR_TURNO"),
            (f"{conv_id}-ctl-u", "user", "CONTROLE_TURNO_ON_POR_TURNO"),
            (f"{conv_id}-ctl-a", "assistant", "CONTROLE_RESPOSTA_ON_POR_TURNO"),
            (f"{conv_id}-later-u", "user", "FATO_TURNO_POSTERIOR_POR_TURNO"),
            (f"{conv_id}-later-a", "assistant", "RESPOSTA_TURNO_POSTERIOR_POR_TURNO"),
        ]
        for msg_id, role, content in messages:
            await db.execute(
                """INSERT INTO messages (id, conversation_id, role, content, memory_eligible)
                   VALUES (?, ?, ?, ?, 1)""",
                (msg_id, conv_id, role, content),
            )
        await db.commit()

    prompt = await _extractor_prompt(extractor_env, user_id, conv_id, f"{conv_id}-later-a")
    assert "CONTROLE_TURNO_ON_POR_TURNO" in prompt
    assert "FATO_TURNO_POSTERIOR_POR_TURNO" in prompt
    assert "SEGREDO_TURNO_OFF_POR_TURNO" not in prompt
    assert "SEGREDO_RESPOSTA_OFF_POR_TURNO" not in prompt


# ── gaps secundários da etapa 03 ─────────────────────────────────────────────

@pytest.mark.asyncio
async def test_extracao_janela_ampla_recupera_turno_elegivel_apos_muitos_off(extractor_env):
    """Muitos turnos off recentes não empurram o turno elegível para fora da janela."""
    await dbmod.init_db()
    user_id = f"ext-{uuid.uuid4().hex[:8]}"
    conv_id = f"conv-{uuid.uuid4().hex[:8]}"
    await _seed_conversation(user_id, conv_id)

    rows = [
        (f"{conv_id}-on1-u", "user", "FATO_ON_ANTIGO_RECUPERAVEL", 1),
        (f"{conv_id}-on1-a", "assistant", "RESPOSTA_ON_ANTIGO", 1),
    ]
    for idx in range(8):
        rows.append((f"{conv_id}-off{idx}-u", "user", f"SEGREDO_OFF_{idx}", 0))
        rows.append((f"{conv_id}-off{idx}-a", "assistant", f"RESPOSTA_OFF_{idx}", 0))
    rows += [
        (f"{conv_id}-on2-u", "user", "FATO_ON_RECENTE", 1),
        (f"{conv_id}-on2-a", "assistant", "RESPOSTA_ON_RECENTE", 1),
    ]
    async with aiosqlite.connect(dbmod.DB_PATH) as db:
        for msg_id, role, content, eligible in rows:
            await db.execute(
                """INSERT INTO messages (id, conversation_id, role, content, memory_eligible)
                   VALUES (?, ?, ?, ?, ?)""",
                (msg_id, conv_id, role, content, eligible),
            )
        await db.commit()

    outcome = await mem_mod.run_memory_extraction_for_turn(
        user_id, conv_id, "fake-extractor", "fake",
        target_message_id=f"{conv_id}-on2-a",
    )
    assert outcome.status == "empty_ok"
    prompt = extractor_env[0][1]["content"]
    assert "FATO_ON_ANTIGO_RECUPERAVEL" in prompt
    assert "FATO_ON_RECENTE" in prompt
    assert "SEGREDO_OFF_0" not in prompt
    assert "SEGREDO_OFF_7" not in prompt


@pytest.mark.asyncio
async def test_sintese_projeto_arquivado_retorna_none_e_preserva_resumo():
    """Projeto arquivado não sintetiza nem com force; gêmeo ativo sintetiza."""
    from backend.projects import memory_job as mjob_mod

    await dbmod.init_db()
    suffix = uuid.uuid4().hex[:8]
    user_id = f"arch-user-{suffix}"
    proj_arch = f"arch-proj-{suffix}"
    proj_live = f"live-proj-{suffix}"
    conv_arch = f"arch-conv-{suffix}"
    conv_live = f"live-conv-{suffix}"

    db = await dbmod.get_db()
    try:
        await db.execute(
            "INSERT INTO users (id, username, password_hash, role) VALUES (?, ?, 'x', 'user')",
            (user_id, user_id),
        )
        await db.execute(
            "INSERT INTO projects (id, user_id, name, archived) VALUES (?, ?, 'Arquivado', 1)",
            (proj_arch, user_id),
        )
        await db.execute(
            "INSERT INTO projects (id, user_id, name, archived) VALUES (?, ?, 'Ativo', 0)",
            (proj_live, user_id),
        )
        for cid, pid in ((conv_arch, proj_arch), (conv_live, proj_live)):
            await db.execute(
                "INSERT INTO conversations (id, user_id, title, project_id) VALUES (?, ?, 'C', ?)",
                (cid, user_id, pid),
            )
            await db.execute(
                """INSERT INTO messages (id, conversation_id, role, content, memory_eligible)
                   VALUES (?, ?, 'user', 'Qual a arquitetura?', 1),
                          (?, ?, 'assistant', 'SQLite local.', 1)""",
                (f"{cid}-u", cid, f"{cid}-a", cid),
            )
        await db.execute(
            """INSERT INTO project_memory (id, project_id, summary_text)
               VALUES (?, ?, 'RESUMO_ANTERIOR_ARQUIVADO')""",
            (f"pm-{suffix}", proj_arch),
        )
        await db.commit()
    finally:
        await db.close()

    assert await mjob_mod.maybe_synthesize_project_memory(proj_arch, force=True) is None
    assert _sync_scalar(
        "SELECT summary_text FROM project_memory WHERE project_id = ?", (proj_arch,)
    ) == "RESUMO_ANTERIOR_ARQUIVADO"

    live_summary = await mjob_mod.maybe_synthesize_project_memory(proj_live, force=True)
    assert live_summary


@pytest.mark.asyncio
async def test_dream_merge_misto_ignorado_e_mesmo_projeto_preserva_escopo():
    """Dream: merge global+projeto é ignorado; dentro do projeto mantém escopo."""
    from backend.memory_dream import DreamOperation, NewFactPayload, apply_dream_operations

    await dbmod.init_db()
    suffix = uuid.uuid4().hex[:8]
    user_id = f"dream-user-{suffix}"
    proj_a = f"dream-proj-a-{suffix}"
    proj_b = f"dream-proj-b-{suffix}"

    db = await dbmod.get_db()
    try:
        await db.execute(
            "INSERT INTO users (id, username, password_hash, role) VALUES (?, ?, 'x', 'user')",
            (user_id, user_id),
        )
        for pid, pname in ((proj_a, "A"), (proj_b, "B")):
            await db.execute(
                "INSERT INTO projects (id, user_id, name) VALUES (?, ?, ?)",
                (pid, user_id, pname),
            )
        fact_rows = [
            (f"g-{suffix}", "global", None, "FATO_GLOBAL_DREAM"),
            (f"a1-{suffix}", "project", proj_a, "FATO_A1_DREAM"),
            (f"a2-{suffix}", "project", proj_a, "FATO_A2_DREAM"),
            (f"b1-{suffix}", "project", proj_b, "FATO_B1_DREAM"),
        ]
        for fid, fscope, fpid, ftext in fact_rows:
            await db.execute(
                """INSERT INTO user_memory
                   (id, user_id, category, fact, fact_key, scope, project_id, is_active, status, version)
                   VALUES (?, ?, 'tech', ?, 'tech.x', ?, ?, 1, 'active', 1)""",
                (fid, user_id, ftext, fscope, fpid),
            )
        await db.commit()
    finally:
        await db.close()

    facts_before = [
        {"id": fid, "category": "tech", "fact": ftext, "fact_key": "tech.x",
         "scope": fscope, "project_id": fpid, "is_pinned": 0, "confidence": 0.9}
        for fid, fscope, fpid, ftext in fact_rows
    ]
    by_id = {f["id"]: f for f in facts_before}

    mixed = DreamOperation(
        action="merge",
        source_fact_ids=[f"g-{suffix}", f"a1-{suffix}"],
        new_fact=NewFactPayload(category="tech", fact_key="tech.x",
                                fact="MARCADOR_MERGE_MISTO_GLOBAL_PROJETO"),
    )
    await apply_dream_operations(user_id, f"dream-{suffix}", [mixed], facts_before)
    assert _sync_scalar(
        "SELECT COUNT(*) FROM user_memory WHERE user_id = ? AND fact = 'MARCADOR_MERGE_MISTO_GLOBAL_PROJETO'",
        (user_id,),
    ) == 0
    # Fontes intactas: nada foi promovido nem arquivado pelo merge inválido.
    for fid in (f"g-{suffix}", f"a1-{suffix}"):
        assert _sync_scalar(
            "SELECT is_active FROM user_memory WHERE id = ?", (fid,)
        ) == 1

    same_proj = DreamOperation(
        action="merge",
        source_fact_ids=[f"a1-{suffix}", f"a2-{suffix}"],
        new_fact=NewFactPayload(category="tech", fact_key="tech.x",
                                fact="MARCADOR_MERGE_MESMO_PROJETO"),
    )
    supersede_b = DreamOperation(
        action="supersede",
        old_fact_id=f"b1-{suffix}",
        new_fact=NewFactPayload(category="tech", fact_key="tech.x",
                                fact="MARCADOR_SUPERSEDE_PROJETO_B"),
    )
    await apply_dream_operations(
        user_id, f"dream-{suffix}", [same_proj, supersede_b], facts_before
    )

    conn = sqlite3.connect(f"file:{dbmod.DB_PATH}?mode=ro", uri=True)
    try:
        merged = conn.execute(
            "SELECT scope, project_id, is_active FROM user_memory WHERE user_id = ? AND fact = 'MARCADOR_MERGE_MESMO_PROJETO'",
            (user_id,),
        ).fetchone()
        superseded = conn.execute(
            "SELECT scope, project_id, is_active FROM user_memory WHERE user_id = ? AND fact = 'MARCADOR_SUPERSEDE_PROJETO_B'",
            (user_id,),
        ).fetchone()
    finally:
        conn.close()
    assert merged == ("project", proj_a, 1)
    assert superseded == ("project", proj_b, 1)
    # O fato global continua global e ativo (não foi promovida criação alguma).
    assert _sync_scalar("SELECT is_active FROM user_memory WHERE id = ?", (f"g-{suffix}",)) == 1
    assert by_id[f"g-{suffix}"]["scope"] == "global"


@pytest.mark.asyncio
async def test_reparo_nao_desativa_homonimos_de_outros_escopos(monkeypatch):
    """Reparo Path A: desativar a chave só atinge o escopo do fato reparado."""
    monkeypatch.setattr(dbmod, "_try_embed_fact", lambda _text: None)
    await dbmod.init_db()
    suffix = uuid.uuid4().hex[:8]
    user_id = f"repair-user-{suffix}"
    proj_a = f"repair-proj-a-{suffix}"
    proj_b = f"repair-proj-b-{suffix}"

    db = await dbmod.get_db()
    try:
        await db.execute(
            "INSERT INTO users (id, username, password_hash, role) VALUES (?, ?, 'x', 'user')",
            (user_id, user_id),
        )
        for pid, pname in ((proj_a, "A"), (proj_b, "B")):
            await db.execute(
                "INSERT INTO projects (id, user_id, name) VALUES (?, ?, ?)",
                (pid, user_id, pname),
            )
        await db.commit()
    finally:
        await db.close()

    target_id = await dbmod.add_memory_fact(
        user_id, "personal", "Tem 8 anos", "personal.note",
        scope="project", project_id=proj_a,
    )
    global_id = await dbmod.add_memory_fact(
        user_id, "personal", "Mora em Lisboa ha 3 anos", "personal.note",
        scope="global",
    )
    proj_b_id = await dbmod.add_memory_fact(
        user_id, "personal", "Mora em Lisboa ha 3 anos", "personal.note",
        scope="project", project_id=proj_b,
    )
    assert len({target_id, global_id, proj_b_id}) == 3

    await mem_mod.repair_identity_family_confusion(user_id)

    # Homônimos de outros escopos seguem ativos e intactos...
    assert _sync_scalar("SELECT is_active FROM user_memory WHERE id = ?", (global_id,)) == 1
    assert _sync_scalar("SELECT is_active FROM user_memory WHERE id = ?", (proj_b_id,)) == 1
    # ...e o alvo foi reclassificado dentro do próprio projeto.
    assert _sync_scalar("SELECT is_active FROM user_memory WHERE id = ?", (target_id,)) == 0
    conn = sqlite3.connect(f"file:{dbmod.DB_PATH}?mode=ro", uri=True)
    try:
        recreated = conn.execute(
            """SELECT scope, project_id FROM user_memory
               WHERE user_id = ? AND fact_key = 'family.child_age' AND is_active = 1""",
            (user_id,),
        ).fetchall()
    finally:
        conn.close()
    assert recreated == [("project", proj_a)]


@pytest.mark.asyncio
async def test_legado_null_scope_dedup_e_deactivate_seguro_por_escopo(monkeypatch):
    """NULL legado deduplica como global; deactivate unknown/sem projeto é no-op."""
    monkeypatch.setattr(dbmod, "_try_embed_fact", lambda _text: None)
    await dbmod.init_db()
    suffix = uuid.uuid4().hex[:8]
    user_id = f"legacy-user-{suffix}"
    proj_a = f"legacy-proj-a-{suffix}"
    proj_b = f"legacy-proj-b-{suffix}"

    db = await dbmod.get_db()
    try:
        await db.execute(
            "INSERT INTO users (id, username, password_hash, role) VALUES (?, ?, 'x', 'user')",
            (user_id, user_id),
        )
        for pid, pname in ((proj_a, "A"), (proj_b, "B")):
            await db.execute(
                "INSERT INTO projects (id, user_id, name) VALUES (?, ?, ?)",
                (pid, user_id, pname),
            )
        await db.execute(
            """INSERT INTO user_memory
               (id, user_id, category, fact, fact_key, scope, project_id, is_active, status, version)
               VALUES (?, ?, 'preference', 'FATO_LEGADO_NULO', 'pref.legado', NULL, NULL, 1, 'active', 1)""",
            (f"legacy-{suffix}", user_id),
        )
        await db.commit()
    finally:
        await db.close()

    same_id = await dbmod.add_memory_fact(
        user_id, "preference", "FATO_LEGADO_ATUALIZADO", "pref.legado", scope="global",
    )
    assert same_id == f"legacy-{suffix}"
    assert _sync_scalar(
        "SELECT COUNT(*) FROM user_memory WHERE user_id = ? AND fact_key = 'pref.legado' AND is_active = 1",
        (user_id,),
    ) == 1

    global_id = await dbmod.add_memory_fact(
        user_id, "tech", "FATO_GLOBAL_CHAVE", "tech.chave", scope="global",
    )
    pa_id = await dbmod.add_memory_fact(
        user_id, "tech", "FATO_PA_CHAVE", "tech.chave", scope="project", project_id=proj_a,
    )
    pb_id = await dbmod.add_memory_fact(
        user_id, "tech", "FATO_PB_CHAVE", "tech.chave", scope="project", project_id=proj_b,
    )

    await dbmod.deactivate_memory_by_key(user_id, "tech.chave", scope="unknown")
    await dbmod.deactivate_memory_by_key(user_id, "tech.chave", scope="project", project_id=None)
    for fid in (global_id, pa_id, pb_id):
        assert _sync_scalar("SELECT is_active FROM user_memory WHERE id = ?", (fid,)) == 1

    await dbmod.deactivate_memory_by_key(user_id, "tech.chave", scope="project", project_id=proj_a)
    assert _sync_scalar("SELECT is_active FROM user_memory WHERE id = ?", (pa_id,)) == 0
    assert _sync_scalar("SELECT is_active FROM user_memory WHERE id = ?", (global_id,)) == 1
    assert _sync_scalar("SELECT is_active FROM user_memory WHERE id = ?", (pb_id,)) == 1


@pytest.mark.asyncio
async def test_dois_usuarios_dois_projetos_mesma_chave_conflitante(monkeypatch):
    """Aceite etapa 03: 2 usuários × 2 projetos × mesma chave conflitante."""
    monkeypatch.setattr(dbmod, "_try_embed_fact", lambda _text: None)
    await dbmod.init_db()
    suffix = uuid.uuid4().hex[:8]
    u1 = f"iso-u1-{suffix}"
    u2 = f"iso-u2-{suffix}"
    p1 = f"iso-p1-{suffix}"
    p2 = f"iso-p2-{suffix}"
    c1 = f"iso-c1-{suffix}"
    c2 = f"iso-c2-{suffix}"

    db = await dbmod.get_db()
    try:
        for uid in (u1, u2):
            await db.execute(
                "INSERT INTO users (id, username, password_hash, role) VALUES (?, ?, 'x', 'user')",
                (uid, uid),
            )
        await db.execute(
            "INSERT INTO projects (id, user_id, name, instructions) VALUES (?, ?, 'P1', 'ctx p1')",
            (p1, u1),
        )
        await db.execute(
            "INSERT INTO projects (id, user_id, name, instructions) VALUES (?, ?, 'P2', 'ctx p2')",
            (p2, u2),
        )
        await db.execute(
            "INSERT INTO conversations (id, user_id, title, project_id) VALUES (?, ?, 'C1', ?)",
            (c1, u1, p1),
        )
        await db.execute(
            "INSERT INTO conversations (id, user_id, title, project_id) VALUES (?, ?, 'C2', ?)",
            (c2, u2, p2),
        )
        await db.commit()
    finally:
        await db.close()

    seeded = []
    for uid, pid, marker in (
        (u1, p1, "FATO_U1_P1_MESMA_CHAVE"),
        (u2, p2, "FATO_U2_P2_MESMA_CHAVE"),
    ):
        seeded.append(await dbmod.add_memory_fact(
            uid, "tech", marker, "tech.framework", scope="project", project_id=pid,
        ))
    for uid, marker in ((u1, "GLOBAL_U1_MESMA_CHAVE"), (u2, "GLOBAL_U2_MESMA_CHAVE")):
        seeded.append(await dbmod.add_memory_fact(
            uid, "tech", marker, "tech.framework", scope="global",
        ))
    async with aiosqlite.connect(dbmod.DB_PATH) as raw:
        for fid in seeded:
            await raw.execute("UPDATE user_memory SET is_pinned = 1 WHERE id = ?", (fid,))
        await raw.commit()

    query = "Qual framework devo usar?"
    on_u2 = await ctx_mod.build_memory_context(
        {"id": u2}, c2, query, True, "ollama", "m",
        request_context=RequestContext(user_id=u2, conversation_id=c2),
        active_project_id=p2,
    )
    assert "FATO_U2_P2_MESMA_CHAVE" in on_u2[0]
    assert "GLOBAL_U2_MESMA_CHAVE" in on_u2[0]
    assert "FATO_U1_P1_MESMA_CHAVE" not in on_u2[0]
    assert "GLOBAL_U1_MESMA_CHAVE" not in on_u2[0]

    on_u1 = await ctx_mod.build_memory_context(
        {"id": u1}, c1, query, True, "ollama", "m",
        request_context=RequestContext(user_id=u1, conversation_id=c1),
        active_project_id=p1,
    )
    assert "FATO_U1_P1_MESMA_CHAVE" in on_u1[0]
    assert "GLOBAL_U1_MESMA_CHAVE" in on_u1[0]
    assert "FATO_U2_P2_MESMA_CHAVE" not in on_u1[0]
    assert "GLOBAL_U2_MESMA_CHAVE" not in on_u1[0]

    off_u2 = await ctx_mod.build_memory_context(
        {"id": u2}, c2, query, False, "ollama", "m",
        request_context=RequestContext(user_id=u2, conversation_id=c2),
        active_project_id=p2,
    )
    assert off_u2 == ("", "nomem")


# ── aceite etapa 03 (revisão): histórico pós-desvínculo, janela, escopo ────

@pytest.mark.asyncio
async def test_historico_apos_desvincular_omite_fontes_do_projeto():
    """Desvincular (project_id=NULL) omite arquivo/irmã do projeto antigo; controle fica."""
    from backend.models import ConversationUpdate
    from backend.routers.conversations import get_conversation, update_conversation

    await dbmod.init_db()
    suffix = uuid.uuid4().hex[:8]
    owner = f"unlink-owner-{suffix}"
    proj_a = f"unlink-proj-a-{suffix}"
    proj_b = f"unlink-proj-b-{suffix}"
    conv_unlink = f"unlink-conv-{suffix}"
    conv_control = f"unlink-conv-ctl-{suffix}"
    conv_source = f"unlink-conv-src-{suffix}"
    src_msg = f"unlink-msg-src-{suffix}"
    file_a = f"unlink-file-a-{suffix}"
    file_b = f"unlink-file-b-{suffix}"
    fact_global = f"unlink-fact-global-{suffix}"

    project_snapshot = [
        {"id": f"file:{file_a}", "kind": "file", "title": "a.txt", "file_id": file_a, "snippet": "TRECHO_A"},
        {"id": f"file:{file_b}", "kind": "file", "title": "b.txt", "file_id": file_b, "snippet": "TRECHO_B"},
        {"id": f"chat:{src_msg}", "kind": "chat", "title": "Fonte A", "conversation_id": conv_source, "message_id": src_msg, "snippet": "TRECHO_CHAT_A"},
    ]
    memory_snapshot = [
        {"id": fact_global, "fact": "FATO_GLOBAL_UNLINK", "scope": "global", "project_id": None, "source_conv_id": conv_unlink, "version": 1},
    ]

    db = await dbmod.get_db()
    try:
        await db.execute(
            "INSERT INTO users (id, username, password_hash, role) VALUES (?, ?, 'x', 'user')",
            (owner, owner),
        )
        await db.execute("INSERT INTO projects (id, user_id, name) VALUES (?, ?, 'A')", (proj_a, owner))
        await db.execute("INSERT INTO projects (id, user_id, name) VALUES (?, ?, 'B')", (proj_b, owner))
        for cid in (conv_unlink, conv_control, conv_source):
            await db.execute(
                "INSERT INTO conversations (id, user_id, title, project_id) VALUES (?, ?, 'C', ?)",
                (cid, owner, proj_a),
            )
        await db.execute(
            "INSERT INTO messages (id, conversation_id, role, content, kind) VALUES (?, ?, 'user', 'PERGUNTA_FONTE_A', '')",
            (src_msg, conv_source),
        )
        await db.execute(
            "INSERT INTO project_files (id, project_id, filename, index_status) VALUES (?, ?, 'a.txt', 'ready')",
            (file_a, proj_a),
        )
        await db.execute(
            "INSERT INTO project_files (id, project_id, filename, index_status) VALUES (?, ?, 'b.txt', 'ready')",
            (file_b, proj_b),
        )
        await db.execute(
            """INSERT INTO user_memory (id, user_id, category, fact, fact_key, scope, project_id, is_active, status, version, source_conv_id)
               VALUES (?, ?, 'preference', 'FATO_GLOBAL_UNLINK', 'pref.unlink', 'global', NULL, 1, 'active', 1, ?)""",
            (fact_global, owner, conv_unlink),
        )
        for cid, asst_id in ((conv_unlink, f"unlink-asst-{suffix}"), (conv_control, f"unlink-asst-ctl-{suffix}")):
            await db.execute(
                """INSERT INTO messages (id, conversation_id, role, content, kind, memory_used_json, project_sources_json)
                   VALUES (?, ?, 'assistant', 'RESPOSTA_DESVINCULADA', '', ?, ?)""",
                (asst_id, cid, json.dumps(memory_snapshot, ensure_ascii=False), json.dumps(project_snapshot, ensure_ascii=False)),
            )
        await db.commit()
    finally:
        await db.close()

    me = {"id": owner, "role": "user"}
    before = await get_conversation(conv_unlink, current_user=me)
    asst_before = next(m for m in before["messages"] if m["content"] == "RESPOSTA_DESVINCULADA")
    before_ids = [s.get("id") for s in asst_before["project_sources"] or []]
    assert f"file:{file_a}" in before_ids
    assert f"chat:{src_msg}" in before_ids

    # Desvincula pela rota normal (PATCH com project_id=None).
    await update_conversation(conv_unlink, ConversationUpdate(project_id=None), current_user=me)
    assert _sync_scalar("SELECT project_id FROM conversations WHERE id = ?", (conv_unlink,)) is None

    detail = await get_conversation(conv_unlink, current_user=me)
    asst = next(m for m in detail["messages"] if m["content"] == "RESPOSTA_DESVINCULADA")
    src_ids = [s.get("id") for s in asst["project_sources"] or []]
    assert f"file:{file_a}" not in src_ids
    assert f"chat:{src_msg}" not in src_ids
    assert f"file:{file_b}" not in src_ids
    mem_ids = [m.get("id") for m in asst["memory_used"] or []]
    assert fact_global in mem_ids

    # Controle: conversa que permanece no projeto A continua vendo as fontes dele.
    detail_ctl = await get_conversation(conv_control, current_user=me)
    asst_ctl = next(m for m in detail_ctl["messages"] if m["content"] == "RESPOSTA_DESVINCULADA")
    ctl_ids = [s.get("id") for s in asst_ctl["project_sources"] or []]
    assert f"file:{file_a}" in ctl_ids
    assert f"chat:{src_msg}" in ctl_ids
    assert f"file:{file_b}" not in ctl_ids


@pytest.mark.asyncio
async def test_extracao_encontra_elegivel_apos_60_off(extractor_env):
    """Elegível seguido de 60 inelegíveis: só o marcador elegível chega ao extrator."""
    await dbmod.init_db()
    user_id = f"ext-{uuid.uuid4().hex[:8]}"
    conv_id = str(uuid.uuid4())
    await _seed_conversation(user_id, conv_id)

    rows = [
        (f"{conv_id}-on-u", "user", "MARCADOR_ELEGIVEL_UNICO", 1),
        (f"{conv_id}-on-a", "assistant", "RESPOSTA_ELEGIVEL_UNICO", 1),
    ]
    for idx in range(30):
        rows.append((f"{conv_id}-off{idx}-u", "user", f"SEGREDO_OFF60_{idx}", 0))
        rows.append((f"{conv_id}-off{idx}-a", "assistant", f"RESPOSTA_OFF60_{idx}", 0))
    async with aiosqlite.connect(dbmod.DB_PATH) as db:
        for msg_id, role, content, eligible in rows:
            await db.execute(
                """INSERT INTO messages (id, conversation_id, role, content, memory_eligible)
                   VALUES (?, ?, ?, ?, ?)""",
                (msg_id, conv_id, role, content, eligible),
            )
        await db.commit()

    outcome = await mem_mod.run_memory_extraction_for_turn(
        user_id, conv_id, "fake-extractor", "fake",
        target_message_id=f"{conv_id}-off29-a",
    )
    assert outcome.status == "empty_ok"
    anchor_rowid = _sync_scalar("SELECT rowid FROM messages WHERE id = ?", (f"{conv_id}-off29-a",))
    assert outcome.processed_rowid == anchor_rowid
    assert extractor_env, "extrator deveria ter sido chamado"
    prompt = extractor_env[0][1]["content"]
    assert "MARCADOR_ELEGIVEL_UNICO" in prompt
    assert "RESPOSTA_ELEGIVEL_UNICO" in prompt
    assert "SEGREDO_OFF60_0" not in prompt
    assert "SEGREDO_OFF60_29" not in prompt


@pytest.mark.asyncio
async def test_reparo_preserva_unknown_e_projeto_sem_projeto_validado(monkeypatch):
    """Reparo: fato unknown ou project sem projeto é recriado como unknown, nunca global."""
    monkeypatch.setattr(dbmod, "_try_embed_fact", lambda _text: None)
    await dbmod.init_db()
    suffix = uuid.uuid4().hex[:8]

    cases = [
        ("unknown", "unknown", None),
        ("proj", "project", None),
    ]
    seeded_cases = []
    db = await dbmod.get_db()
    try:
        for label, scope, pid in cases:
            uid = f"repair2-{label}-{suffix}"
            proj = f"repair2-proj-{label}-{suffix}"
            await db.execute(
                "INSERT INTO users (id, username, password_hash, role) VALUES (?, ?, 'x', 'user')",
                (uid, uid),
            )
            await db.execute(
                "INSERT INTO projects (id, user_id, name) VALUES (?, ?, 'P')",
                (proj, uid),
            )
            target_id = f"repair2-target-{label}-{suffix}"
            await db.execute(
                """INSERT INTO user_memory
                       (id, user_id, category, fact, fact_key, scope, project_id, scope_verified, is_active, status, version)
                   VALUES (?, ?, 'personal', 'Tem 8 anos', 'personal.note', ?, ?, 1, 1, 'active', 1)""",
                (target_id, uid, scope, pid),
            )
            hom_global = f"repair2-homg-{label}-{suffix}"
            hom_proj = f"repair2-homp-{label}-{suffix}"
            await db.execute(
                """INSERT INTO user_memory
                       (id, user_id, category, fact, fact_key, scope, project_id, scope_verified, is_active, status, version)
                   VALUES (?, ?, 'personal', 'Mora em Lisboa ha 3 anos', 'personal.note', 'global', NULL, 1, 1, 'active', 1),
                          (?, ?, 'personal', 'Mora em Lisboa ha 3 anos', 'personal.note', 'project', ?, 1, 1, 'active', 1)""",
                (hom_global, uid, hom_proj, uid, proj),
            )
            seeded_cases.append((uid, target_id, hom_global, hom_proj))
        await db.commit()
    finally:
        await db.close()

    for uid, target_id, hom_global, hom_proj in seeded_cases:
        await mem_mod.repair_identity_family_confusion(uid)
        assert _sync_scalar("SELECT is_active FROM user_memory WHERE id = ?", (target_id,)) == 0
        assert _sync_scalar("SELECT is_active FROM user_memory WHERE id = ?", (hom_global,)) == 1
        assert _sync_scalar("SELECT is_active FROM user_memory WHERE id = ?", (hom_proj,)) == 1
        conn = sqlite3.connect(f"file:{dbmod.DB_PATH}?mode=ro", uri=True)
        try:
            recreated = conn.execute(
                """SELECT scope, project_id FROM user_memory
                   WHERE user_id = ? AND fact_key = 'family.child_age' AND is_active = 1""",
                (uid,),
            ).fetchall()
        finally:
            conn.close()
        assert recreated == [("unknown", None)], (uid, recreated)
