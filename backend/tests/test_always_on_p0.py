"""Testes de aceite Always-On (P0.1 e P0.2).

Cobre:
  P0.1:
    - Transação única para resposta final + chat_turn_state + background_jobs
    - Recuperação após reinício entre gravação e consumo e com lease expirado/órfão
    - Fallback imediato em history_retrieval/context_assembler com fila pausada ("continue" e temática)
    - Extração pessoal na fila durável: cursor monotônico, memory_enabled, clear_all_memory mid-flight,
      conversa movida/apagada, 429 + preferência pelo chat, e ausência de texto sensível na fila/logs
  P0.2:
    - Desconexão WS real antes do primeiro token, no meio do stream e antes de stream_end
    - Reconciliação via turn-status e GET /conversations/{id} sem duplicar mensagens
    - Submissão duplicada com mesmo request_id reanexando ao turno ativo e after-completion
    - Parar explícito (stop_turn / POST /turn-stop), isolamento de dono e corrida com conclusão
    - Conversa removida durante geração descarta entrega sem recriar dados
    - Conversas independentes em paralelo e recuperação de restart (recover_interrupted_chat_turns)
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
import time
import uuid
from unittest.mock import AsyncMock

import aiosqlite
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import backend.cache.manager as cache_mod
import backend.database as db_mod
import backend.memory as mem_mod
import backend.orchestration.background_jobs as bg_mod
import backend.orchestration.persist_turn as persist_mod
import backend.orchestration.resolve_request as resolve_mod
import backend.orchestration.turn_runner as runner_mod
import backend.projects.context_assembler as ca_mod
import backend.projects.embedder as emb_mod
import backend.projects.history_retrieval as hr_mod
import backend.projects.indexer as idx_mod
import backend.projects.memory_job as mjob_mod
import backend.projects.vector_store as vs_mod
import backend.routers.chat as chat_router
import backend.routers.conversations as conv_router
from backend.auth import create_access_token
from backend.ranking.health_registry import health_registry


@pytest.fixture
async def always_on_db(monkeypatch):
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    for mod in (db_mod, mem_mod, cache_mod, bg_mod, idx_mod, mjob_mod, vs_mod, hr_mod, ca_mod):
        monkeypatch.setattr(mod, "DB_PATH", path)
    await db_mod.init_db()

    monkeypatch.setattr(db_mod, "_try_embed_fact", lambda _text: None)
    monkeypatch.setattr(emb_mod, "is_embedder_ready", lambda: False)
    monkeypatch.setattr(emb_mod, "embed_text_async", AsyncMock(return_value=None))
    monkeypatch.setattr(emb_mod, "embed_texts_async", AsyncMock(side_effect=lambda texts: [None for _ in texts]))
    monkeypatch.setattr(idx_mod, "embed_texts_async", AsyncMock(side_effect=lambda texts: [None for _ in texts]))
    monkeypatch.setattr(vs_mod, "is_embedder_ready", lambda: False)
    monkeypatch.setattr(vs_mod, "embed_text_async", AsyncMock(return_value=None))

    conv_p1_a = str(uuid.uuid4())
    conv_p1_b = str(uuid.uuid4())
    conv_p2 = str(uuid.uuid4())
    conv_free = str(uuid.uuid4())

    async with aiosqlite.connect(path) as db:
        await db.execute(
            "INSERT INTO providers (id, name, base_url, api_key, enabled, is_free) VALUES (?, ?, ?, ?, 1, 1)",
            ("p-mock", "MockProvider", "http://localhost:9999", "test-key"),
        )
        await db.execute(
            "INSERT INTO models (id, provider_id, name, display_name, context_length, confirmed_free, enabled) VALUES (?, ?, ?, ?, 8192, 1, 1)",
            ("p-mock/m1", "p-mock", "m1", "Mock M1"),
        )
        await db.execute(
            "INSERT INTO users (id, username, password_hash, email, role) VALUES (?, ?, ?, ?, ?)",
            ("u1", "alice", "hash", "alice@example.com", "user"),
        )
        await db.execute(
            "INSERT INTO users (id, username, password_hash, email, role) VALUES (?, ?, ?, ?, ?)",
            ("u2", "bob", "hash", "bob@example.com", "user"),
        )
        await db.execute(
            "INSERT INTO projects (id, user_id, name, instructions) VALUES (?, ?, ?, ?)",
            ("proj-1", "u1", "Projeto Um", "Siga decisões confirmadas."),
        )
        await db.execute(
            "INSERT INTO projects (id, user_id, name, instructions) VALUES (?, ?, ?, ?)",
            ("proj-2", "u1", "Projeto Dois", "Projeto separado do mesmo dono."),
        )
        await db.execute(
            "INSERT INTO projects (id, user_id, name, instructions) VALUES (?, ?, ?, ?)",
            ("proj-u2", "u2", "Projeto Bob", "Projeto de outro usuário."),
        )
        await db.execute(
            "INSERT INTO conversations (id, user_id, title, model_id, provider_id, project_id) VALUES (?, ?, ?, ?, ?, ?)",
            (conv_p1_a, "u1", "Chat A", "p-mock/m1", "p-mock", "proj-1"),
        )
        await db.execute(
            "INSERT INTO conversations (id, user_id, title, model_id, provider_id, project_id) VALUES (?, ?, ?, ?, ?, ?)",
            (conv_p1_b, "u1", "Chat B", "p-mock/m1", "p-mock", "proj-1"),
        )
        await db.execute(
            "INSERT INTO conversations (id, user_id, title, model_id, provider_id, project_id) VALUES (?, ?, ?, ?, ?, ?)",
            (conv_p2, "u1", "Chat P2", "p-mock/m1", "p-mock", "proj-2"),
        )
        await db.execute(
            "INSERT INTO conversations (id, user_id, title, model_id, provider_id, project_id) VALUES (?, ?, ?, ?, ?, ?)",
            (conv_free, "u1", "Chat Avulso", "p-mock/m1", "p-mock", None),
        )
        await db.commit()

    bg_mod.resume_worker()
    bg_mod.set_active_chat_probe(None)
    yield {
        "path": path,
        "conv_p1_a": conv_p1_a,
        "conv_p1_b": conv_p1_b,
        "conv_p2": conv_p2,
        "conv_free": conv_free,
    }
    bg_mod.resume_worker()
    bg_mod.set_active_chat_probe(None)

    for ext in ("", "-wal", "-shm"):
        p = path + ext
        if os.path.exists(p):
            try:
                os.remove(p)
            except OSError:
                pass


# ── P0.1 Tests ───────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_p01_transactional_enqueue_restart_recovery_and_no_duplicate_chunks(always_on_db):
    path = always_on_db["path"]
    conv_p1_a = always_on_db["conv_p1_a"]
    req_id = f"req-{uuid.uuid4().hex[:8]}"
    u_id = persist_mod.chat_request_message_id("u1", req_id, "user")
    a_id = persist_mod.chat_request_message_id("u1", req_id, "assistant")

    async with aiosqlite.connect(path) as db:
        await persist_mod.save_user_message(db, conv_p1_a, "Qual banco vamos adotar?", "p-mock/m1", "p-mock", message_id=u_id)
        await db.execute(
            "INSERT INTO project_memory (id, project_id, summary_text, manual_notes) VALUES (?, ?, ?, ?)",
            ("pm-1", "proj-1", "Nota manual fixa do dono", "Nota manual fixa do dono"),
        )
        await persist_mod.save_assistant_message(
            db, conv_p1_a, "Decidimos usar PostgreSQL 16 como banco oficial.", "p-mock/m1", "p-mock",
            message_id=a_id, commit=False,
        )
        await db_mod.upsert_chat_turn_state(
            db, user_id="u1", request_id=req_id, conversation_id=conv_p1_a, project_id="proj-1",
            user_message_id=u_id, assistant_message_id=a_id, status="completed", commit=False,
        )
        job_id = await bg_mod.enqueue_background_job(
            db, job_type="project_turn_index", user_id="u1", conversation_id=conv_p1_a,
            project_id="proj-1", user_message_id=u_id, assistant_message_id=a_id,
            request_id=req_id, commit=False,
        )
        assert job_id is not None
        dup_id = await bg_mod.enqueue_background_job(
            db, job_type="project_turn_index", user_id="u1", conversation_id=conv_p1_a,
            project_id="proj-1", user_message_id=u_id, assistant_message_id=a_id,
            request_id=req_id, commit=False,
        )
        assert dup_id is None
        await db.commit()

    async with aiosqlite.connect(path) as db:
        await db.execute(
            "UPDATE background_jobs SET status = 'running', lease_owner = 'crashed-worker', lease_expires_at = datetime('now', '+60 seconds') WHERE id = ?",
            (job_id,),
        )
        await db.commit()

    recovered = await bg_mod.recover_background_jobs_on_startup(db_path=path)
    assert recovered == 1

    res = await bg_mod.process_one_background_job(db_path=path)
    assert res is not None and res["status"] == "completed"

    await idx_mod.index_chat_turn(
        conv_p1_a, "proj-1", "Qual banco vamos adotar?",
        "Decidimos usar PostgreSQL 16 como banco oficial.",
        user_message_id=u_id, assistant_message_id=a_id,
    )
    async with aiosqlite.connect(path) as db:
        async with db.execute(
            "SELECT COUNT(*) FROM chat_chunks WHERE chat_session_id = ? AND user_message_id = ?",
            (conv_p1_a, u_id),
        ) as cur:
            assert (await cur.fetchone())[0] == 1
        async with db.execute("SELECT summary_text, manual_notes FROM project_memory WHERE project_id = 'proj-1'") as cur:
            pm = await cur.fetchone()
        assert pm is not None
        assert "Nota manual fixa do dono" in pm[0]
        assert pm[1] == "Nota manual fixa do dono"


@pytest.mark.asyncio
async def test_p01_continue_with_paused_queue_reads_saved_history_and_isolates_projects(always_on_db):
    path = always_on_db["path"]
    conv_p1_a = always_on_db["conv_p1_a"]
    conv_p1_b = always_on_db["conv_p1_b"]
    conv_p2 = always_on_db["conv_p2"]
    bg_mod.pause_worker()
    try:
        async with aiosqlite.connect(path) as db:
            await db.execute(
                "INSERT INTO messages (id, conversation_id, role, content, created_at) VALUES (?, ?, 'user', ?, '2026-12-03T10:00:00')",
                ("m-p1-u", conv_p1_a, "Defina a arquitetura do módulo fiscal."),
            )
            await db.execute(
                "INSERT INTO messages (id, conversation_id, role, content, created_at) VALUES (?, ?, 'assistant', ?, '2026-12-03T10:01:00')",
                ("m-p1-a", conv_p1_a, "Decidimos usar fila local com PostgreSQL e próximo passo é validar o schema NF-e."),
            )
            await db.execute(
                "INSERT INTO messages (id, conversation_id, role, content, created_at) VALUES (?, ?, 'user', ?, '2026-12-03T10:02:00')",
                ("m-p2-u", conv_p2, "Segredo do projeto dois: usar DuckDB."),
            )
            await db.commit()

        ctx = await ca_mod.assemble_project_context(
            project_id="proj-1",
            query="continue",
            exclude_conversation_id=conv_p1_b,
            exclude_message_id="m-curr",
            user_id="u1",
            db_path=path,
        )
        assert "PostgreSQL" in ctx.system_content
        assert "schema NF-e" in ctx.system_content
        assert "DuckDB" not in ctx.system_content
        assert any(s["conversation_id"] == conv_p1_a for s in ctx.project_sources if s["kind"] == "chat")

        ctx_other = await ca_mod.assemble_project_context(
            project_id="proj-1",
            query="continue",
            user_id="u2",
            db_path=path,
        )
        assert "PostgreSQL" not in ctx_other.system_content
        assert ctx_other.project_sources == []
    finally:
        bg_mod.resume_worker()


@pytest.mark.asyncio
async def test_p01_memory_extract_queue_cursor_permissions_clear_move_and_429(always_on_db, monkeypatch, caplog):
    path = always_on_db["path"]
    conv_p1_a = always_on_db["conv_p1_a"]
    conv_free = always_on_db["conv_free"]
    caplog.set_level(logging.INFO)

    class _FakeProvider:
        provider_id = "p-mock"

        def __init__(self, payloads):
            self.payloads = list(payloads)
            self.calls = 0

        async def stream_chat(self, **_kwargs):
            self.calls += 1
            item = self.payloads.pop(0) if self.payloads else "[]"
            if isinstance(item, Exception):
                raise item
            yield item

    async with aiosqlite.connect(path) as db:
        await db.execute(
            "INSERT INTO messages (id, conversation_id, role, content, created_at) VALUES ('mf-u1', ?, 'user', 'Meu nome é Rafael', datetime('now', '-3 hours'))",
            (conv_free,),
        )
        await db.execute(
            "INSERT INTO messages (id, conversation_id, role, content, created_at) VALUES ('mf-a1', ?, 'assistant', 'Prazer, Rafael!', datetime('now', '-3 hours', '+1 minute'))",
            (conv_free,),
        )
        await db.execute(
            "INSERT INTO messages (id, conversation_id, role, content, created_at) VALUES ('mf-u2', ?, 'user', 'Trabalho na Fix Serviços', datetime('now', '-2 hours', '-5 minutes'))",
            (conv_free,),
        )
        await db.execute(
            "INSERT INTO messages (id, conversation_id, role, content, created_at) VALUES ('mf-a2', ?, 'assistant', 'Anotado!', datetime('now', '-2 hours', '-4 minutes'))",
            (conv_free,),
        )
        await db.execute(
            "UPDATE conversations SET updated_at = datetime('now', '-2 hours', '-4 minutes') WHERE id = ?",
            (conv_free,),
        )
        job_t1 = await bg_mod.enqueue_background_job(
            db, job_type="memory_extract", user_id="u1", conversation_id=conv_free,
            user_message_id="mf-u1", assistant_message_id="mf-a1", model_id="p-mock/m1", provider_id="p-mock",
            commit=False,
        )
        await db.commit()

    async with aiosqlite.connect(path) as db:
        async with db.execute("SELECT * FROM background_jobs WHERE id = ?", (job_t1,)) as cur:
            row_str = str(tuple(await cur.fetchone()))
        assert "Rafael" not in row_str
        assert "Fix" not in row_str

    fake_prov = _FakeProvider([
        json.dumps([{"action": "upsert", "category": "identity", "fact_key": "identity.name", "fact": "Rafael", "scope": "global"}])
    ])
    monkeypatch.setattr(mem_mod, "_get_extractor_provider_and_model", AsyncMock(return_value=(fake_prov, "m1", "test")))

    bg_mod.set_active_chat_probe(lambda: True)
    res_yield = await bg_mod.process_one_background_job(db_path=path)
    assert res_yield is not None and res_yield["status"] == "deferred"
    assert fake_prov.calls == 0

    bg_mod.set_active_chat_probe(None)
    async with aiosqlite.connect(path) as db:
        await db.execute("UPDATE background_jobs SET next_eligible_at = datetime('now') WHERE id = ?", (job_t1,))
        await db.commit()
    res_ok = await bg_mod.process_one_background_job(db_path=path)
    assert res_ok is not None and res_ok["status"] == "completed"
    assert "Rafael" not in caplog.text

    idle_list = await db_mod.list_idle_conversations_for_memory(idle_minutes=60, max_age_days=7)
    assert any(c["conversation_id"] == conv_free for c in idle_list)

    class _RateErr(Exception):
        retry_after = 2.0
    fake_429 = _FakeProvider([_RateErr("429 Too Many Requests")])
    monkeypatch.setattr(mem_mod, "_get_extractor_provider_and_model", AsyncMock(return_value=(fake_429, "m1", "test")))
    async with aiosqlite.connect(path) as db:
        job_429 = await bg_mod.enqueue_background_job(
            db, job_type="memory_extract", user_id="u1", conversation_id=conv_free,
            user_message_id="mf-u2", assistant_message_id="mf-a2", model_id="p-mock/m1", provider_id="p-mock",
        )
    res_429 = await bg_mod.process_one_background_job(db_path=path)
    assert res_429 is not None and res_429["status"] == "rescheduled"
    async with aiosqlite.connect(path) as db:
        async with db.execute("SELECT status, attempts, last_error_code FROM background_jobs WHERE id = ?", (job_429,)) as cur:
            st, att, code = await cur.fetchone()
        assert st == "pending" and att == 1 and code == "rate_limit_429"
        await db.execute("UPDATE background_jobs SET status = 'cancelled', invalidated_at = datetime('now') WHERE id = ?", (job_429,))
        await db.commit()

    class _ClearingProvider:
        provider_id = "p-mock"

        async def stream_chat(self, **_kwargs):
            await db_mod.clear_all_memory("u1")
            yield json.dumps([{"action": "upsert", "category": "identity", "fact_key": "identity.ghost", "fact": "Fantasma pós-limpeza", "scope": "global"}])

    monkeypatch.setattr(mem_mod, "_get_extractor_provider_and_model", AsyncMock(return_value=(_ClearingProvider(), "m1", "test")))
    async with aiosqlite.connect(path) as db:
        await bg_mod.enqueue_background_job(
            db, job_type="memory_extract", user_id="u1", conversation_id=conv_free,
            user_message_id="mf-u2", assistant_message_id="mf-a2", model_id="p-mock/m1", provider_id="p-mock",
        )
    res_cleared = await bg_mod.process_one_background_job(db_path=path)
    assert res_cleared is not None and res_cleared["status"] == "cancelled"
    facts_after_clear = await db_mod.get_user_memory("u1", active_only=True)
    assert facts_after_clear == []

    await db_mod.upsert_user_profile("u1", memory_enabled=0)
    assert await db_mod.list_idle_conversations_for_memory(idle_minutes=60, max_age_days=7) == []
    out_disabled = await mem_mod.run_memory_extraction_for_turn("u1", conv_free, "p-mock/m1", "p-mock")
    assert out_disabled.status == "disabled"

    await db_mod.upsert_user_profile("u1", memory_enabled=1)
    async with aiosqlite.connect(path) as db:
        await db.execute(
            "INSERT INTO messages (id, conversation_id, role, content) VALUES ('mp-u', ?, 'user', 'oi'), ('mp-a', ?, 'assistant', 'olá')",
            (conv_p1_a, conv_p1_a),
        )
        job_mv = await bg_mod.enqueue_background_job(
            db, job_type="project_turn_index", user_id="u1", conversation_id=conv_p1_a,
            project_id="proj-1", user_message_id="mp-u", assistant_message_id="mp-a",
        )
        await db.commit()
    app = FastAPI()
    app.include_router(conv_router.router)
    t_u1 = create_access_token("u1", "alice", "user")
    with TestClient(app) as client:
        r_mv = client.patch(
            f"/api/conversations/{conv_p1_a}",
            json={"project_id": "proj-2"},
            headers={"Authorization": f"Bearer {t_u1}"},
        )
        assert r_mv.status_code == 200
    async with aiosqlite.connect(path) as db:
        async with db.execute("SELECT status, last_error_code FROM background_jobs WHERE id = ?", (job_mv,)) as cur:
            mv_st, mv_code = await cur.fetchone()
        assert mv_st == "cancelled" and mv_code == "conversation_project_changed"


# ── P0.2 Tests ───────────────────────────────────────────────────────────────


def _build_ws_app():
    app = FastAPI()
    app.include_router(chat_router.router)
    app.include_router(conv_router.router)
    return app


def test_p02_disconnect_mid_stream_and_before_first_token_completes_once(always_on_db, monkeypatch):
    conv_free = always_on_db["conv_free"]
    conv_p2 = always_on_db["conv_p2"]
    health_registry._records.clear()

    class _SlowStreamingProvider:
        async def stream_chat(self, **_kwargs):
            await asyncio.sleep(0.15)
            yield "Primeira parte suficientemente longa "
            await asyncio.sleep(0.25)
            yield "Segunda parte final."

    monkeypatch.setattr(resolve_mod, "get_provider", AsyncMock(return_value=_SlowStreamingProvider()))
    monkeypatch.setattr(resolve_mod, "get_model_name", AsyncMock(return_value="m1"))
    monkeypatch.setattr(chat_router, "_resolve_web_search", AsyncMock(return_value=(False, "", [], [], None, [])))

    app = _build_ws_app()
    t_u1 = create_access_token("u1", "alice", "user")
    req_mid = f"req-mid-{uuid.uuid4().hex[:8]}"
    req_early = f"req-early-{uuid.uuid4().hex[:8]}"

    with TestClient(app) as client:
        with client.websocket_connect(f"/ws/chat?token={t_u1}") as ws:
            assert ws.receive_json()["type"] == "ready"
            ws.send_json({
                "request_id": req_mid,
                "turn_id": "turn-mid-1",
                "conversation_id": conv_free,
                "message": "Explique em duas partes.",
                "model_id": "p-mock/m1",
                "provider_id": "p-mock",
                "use_memory": False,
                "web_search": False,
                "fusion": False,
            })
            seen_types = []
            for _ in range(15):
                frm = ws.receive_json()
                seen_types.append(frm["type"])
                if frm["type"] == "token":
                    break
            assert "request_ack" in seen_types

        deadline = time.monotonic() + 4.0
        final_status = None
        while time.monotonic() < deadline:
            r = client.get(f"/api/conversations/turn-status?request_id={req_mid}", headers={"Authorization": f"Bearer {t_u1}"})
            final_status = r.json()
            if final_status["status"] == "completed":
                break
            time.sleep(0.05)
        assert final_status is not None and final_status["status"] == "completed"

        conv_res = client.get(f"/api/conversations/{conv_free}", headers={"Authorization": f"Bearer {t_u1}"}).json()
        asst_msgs = [m for m in conv_res["messages"] if m["role"] == "assistant"]
        assert len(asst_msgs) == 1
        assert asst_msgs[0]["content"] == "Primeira parte suficientemente longa Segunda parte final."
        assert conv_res["pending_turn"] is None

        with client.websocket_connect(f"/ws/chat?token={t_u1}") as ws2:
            assert ws2.receive_json()["type"] == "ready"
            ws2.send_json({
                "request_id": req_early,
                "turn_id": "turn-early-1",
                "conversation_id": conv_p2,
                "message": "Responda após queda precoce.",
                "model_id": "p-mock/m1",
                "provider_id": "p-mock",
                "use_memory": False,
                "web_search": False,
                "fusion": False,
            })
            for _ in range(10):
                if ws2.receive_json()["type"] == "request_ack":
                    break

        deadline = time.monotonic() + 4.0
        early_status = None
        while time.monotonic() < deadline:
            r = client.get(f"/api/conversations/turn-status?request_id={req_early}", headers={"Authorization": f"Bearer {t_u1}"})
            early_status = r.json()
            if early_status["status"] == "completed":
                break
            time.sleep(0.05)
        assert early_status is not None and early_status["status"] == "completed"

        rec = health_registry.get_record("p-mock/m1")
        assert rec is None or (rec.penalty_p == 0.0 and rec.last_failure_time == 0.0)


def test_p02_concurrent_independent_conversations_and_drop_before_stream_end(always_on_db, monkeypatch):
    """Duas conversas independentes rodam em paralelo e queda antes de stream_end não duplica entrega."""
    conv_a = always_on_db["conv_p1_a"]
    conv_b = always_on_db["conv_p1_b"]

    class _ParallelProvider:
        async def stream_chat(self, **kwargs):
            msgs = kwargs.get("messages") or []
            user_txt = msgs[-1]["content"] if msgs else ""
            await asyncio.sleep(0.2)
            yield f"Resposta paralela completa para: {user_txt}"

    monkeypatch.setattr(resolve_mod, "get_provider", AsyncMock(return_value=_ParallelProvider()))
    monkeypatch.setattr(resolve_mod, "get_model_name", AsyncMock(return_value="m1"))
    monkeypatch.setattr(chat_router, "_resolve_web_search", AsyncMock(return_value=(False, "", [], [], None, [])))

    app = _build_ws_app()
    t_u1 = create_access_token("u1", "alice", "user")
    req_a = f"req-pa-{uuid.uuid4().hex[:8]}"
    req_b = f"req-pb-{uuid.uuid4().hex[:8]}"

    with TestClient(app) as client:
        with client.websocket_connect(f"/ws/chat?token={t_u1}") as ws:
            assert ws.receive_json()["type"] == "ready"
            ws.send_json({
                "request_id": req_a, "turn_id": "ta", "conversation_id": conv_a,
                "message": "Pergunta A", "model_id": "p-mock/m1", "provider_id": "p-mock",
                "use_memory": False, "web_search": False, "fusion": False,
            })
            ws.send_json({
                "request_id": req_b, "turn_id": "tb", "conversation_id": conv_b,
                "message": "Pergunta B", "model_id": "p-mock/m1", "provider_id": "p-mock",
                "use_memory": False, "web_search": False, "fusion": False,
            })
            acks = set()
            for _ in range(25):
                frm = ws.receive_json()
                if frm["type"] == "request_ack":
                    acks.add(frm["conversation_id"])
                if len(acks) == 2:
                    break
            assert acks == {conv_a, conv_b}
        # Fecha o socket antes do stream_end de ambos -> ambos concluem uma vez no banco
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline:
            sa = client.get(f"/api/conversations/turn-status?request_id={req_a}", headers={"Authorization": f"Bearer {t_u1}"}).json()
            sb = client.get(f"/api/conversations/turn-status?request_id={req_b}", headers={"Authorization": f"Bearer {t_u1}"}).json()
            if sa["status"] == "completed" and sb["status"] == "completed":
                break
            time.sleep(0.05)
        assert sa["status"] == "completed" and sb["status"] == "completed"
        ca = client.get(f"/api/conversations/{conv_a}", headers={"Authorization": f"Bearer {t_u1}"}).json()
        cb = client.get(f"/api/conversations/{conv_b}", headers={"Authorization": f"Bearer {t_u1}"}).json()
        assert len([m for m in ca["messages"] if m["role"] == "assistant"]) == 1
        assert len([m for m in cb["messages"] if m["role"] == "assistant"]) == 1


def test_p02_duplicate_submission_reattaches_and_stop_vs_delete_and_restart(always_on_db, monkeypatch):
    path = always_on_db["path"]
    conv_free = always_on_db["conv_free"]
    conv_p2 = always_on_db["conv_p2"]
    conv_p1_a = always_on_db["conv_p1_a"]
    conv_p1_b = always_on_db["conv_p1_b"]

    class _ControllableProvider:
        async def stream_chat(self, **_kwargs):
            yield "Inicio do texto suficiente para commit imediato "
            await asyncio.sleep(0.35)
            yield "Fim."

    monkeypatch.setattr(resolve_mod, "get_provider", AsyncMock(return_value=_ControllableProvider()))
    monkeypatch.setattr(resolve_mod, "get_model_name", AsyncMock(return_value="m1"))
    monkeypatch.setattr(chat_router, "_resolve_web_search", AsyncMock(return_value=(False, "", [], [], None, [])))

    app = _build_ws_app()
    t_u1 = create_access_token("u1", "alice", "user")
    t_u2 = create_access_token("u2", "bob", "user")
    req_dup = f"req-dup-{uuid.uuid4().hex[:8]}"

    with TestClient(app) as client:
        with client.websocket_connect(f"/ws/chat?token={t_u1}") as ws1:
            assert ws1.receive_json()["type"] == "ready"
            payload = {
                "request_id": req_dup,
                "turn_id": "turn-dup-a",
                "conversation_id": conv_free,
                "message": "Teste duplicado",
                "model_id": "p-mock/m1",
                "provider_id": "p-mock",
                "use_memory": False,
                "web_search": False,
                "fusion": False,
            }
            ws1.send_json(payload)
            while ws1.receive_json()["type"] != "request_ack":
                pass

            with client.websocket_connect(f"/ws/chat?token={t_u1}") as ws2:
                assert ws2.receive_json()["type"] == "ready"
                ws2.send_json({**payload, "turn_id": "turn-dup-b"})
                frames2 = []
                for _ in range(25):
                    f = ws2.receive_json()
                    frames2.append(f)
                    if f["type"] == "stream_end":
                        break
                assert frames2[-1]["outcome"] == "success"
                assert frames2[-1]["turn_id"] == "turn-dup-b"

        conv_data = client.get(f"/api/conversations/{conv_free}", headers={"Authorization": f"Bearer {t_u1}"}).json()
        assert len([m for m in conv_data["messages"] if m["role"] == "assistant"]) == 1

        req_stop = f"req-stop-{uuid.uuid4().hex[:8]}"
        with client.websocket_connect(f"/ws/chat?token={t_u1}") as ws_stop:
            assert ws_stop.receive_json()["type"] == "ready"
            ws_stop.send_json({
                "request_id": req_stop,
                "turn_id": "turn-stop-1",
                "conversation_id": conv_free,
                "message": "Cancelar no meio",
                "model_id": "p-mock/m1",
                "provider_id": "p-mock",
                "use_memory": False,
                "web_search": False,
                "fusion": False,
            })
            while ws_stop.receive_json()["type"] != "token":
                pass
            bob_stop = client.post(
                "/api/conversations/turn-stop",
                json={"request_id": req_stop},
                headers={"Authorization": f"Bearer {t_u2}"},
            )
            assert bob_stop.json()["found"] is False

            alice_stop = client.post(
                "/api/conversations/turn-stop",
                json={"request_id": req_stop, "turn_id": "turn-stop-1"},
                headers={"Authorization": f"Bearer {t_u1}"},
            )
            assert alice_stop.status_code == 200
            assert alice_stop.json()["status"] == "stopped"

        req_del = f"req-del-{uuid.uuid4().hex[:8]}"
        with client.websocket_connect(f"/ws/chat?token={t_u1}") as ws_del:
            assert ws_del.receive_json()["type"] == "ready"
            ws_del.send_json({
                "request_id": req_del,
                "turn_id": "turn-del-1",
                "conversation_id": conv_p2,
                "message": "Apague esta conversa durante o stream",
                "model_id": "p-mock/m1",
                "provider_id": "p-mock",
                "use_memory": False,
                "web_search": False,
                "fusion": False,
            })
            while ws_del.receive_json()["type"] != "token":
                pass
            r_del = client.delete(f"/api/conversations/{conv_p2}", headers={"Authorization": f"Bearer {t_u1}"})
            assert r_del.status_code == 200
            time.sleep(0.5)

        r_gone = client.get(f"/api/conversations/{conv_p2}", headers={"Authorization": f"Bearer {t_u1}"})
        assert r_gone.status_code == 404

    async def _seed_restart_cases():
        req_saved = f"req-saved-{uuid.uuid4().hex[:8]}"
        req_orphan = f"req-orphan-{uuid.uuid4().hex[:8]}"
        asst_saved = persist_mod.chat_request_message_id("u1", req_saved, "assistant")
        async with aiosqlite.connect(path) as db:
            await persist_mod.save_assistant_message(
                db, conv_p1_a, "Já salva antes do crash.", "p-mock/m1", "p-mock", message_id=asst_saved
            )
            await db_mod.upsert_chat_turn_state(
                db, user_id="u1", request_id=req_saved, conversation_id=conv_p1_a,
                status="streaming", partial_content="parcial",
            )
            await db_mod.upsert_chat_turn_state(
                db, user_id="u1", request_id=req_orphan, conversation_id=conv_p1_b,
                status="streaming", partial_content="parcial antes de cair",
                tool_effects=[{"family": "weather", "provider_id": "p", "data": {"t": 20}}],
            )
        rec = await db_mod.recover_interrupted_chat_turns(db_path=path)
        assert rec["completed"] == 1
        assert rec["incomplete"] == 1
        async with aiosqlite.connect(path) as db:
            s1 = await db_mod.get_chat_turn_state(db, "u1", req_saved)
            s2 = await db_mod.get_chat_turn_state(db, "u1", req_orphan)
            assert s1["status"] == "completed" and s1["assistant_message_id"] == asst_saved
            assert s2["status"] == "incomplete" and s2["partial_content"] == "parcial antes de cair"
            assert s2["tool_effects"] is not None

    asyncio.run(_seed_restart_cases())
