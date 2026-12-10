"""Vínculo de citações inline ↔ fontes (meta-harness etapa 02, item 4).

Com provedores/busca falsos e SQLite descartável (conftest):
- formatter: fontes fora de ordem (página lida/artigo antes dos resultados),
  duplicadas e descartadas (localhost, IP privado, URL com credencial) —
  o corpo enviado ao modelo só traz entradas canônicas, uma vez cada, com
  o índice que as mesmas fontes terão no streaming/histórico/UI;
- caminho WS completo: o ``<dados_web>`` capturado no histórico do modelo,
  o ``stream_end.web_search_sources``, a linha persistida e o GET da
  conversa reaberta apontam os mesmos índices para as mesmas URLs;
- cache: trocar a ordem das fontes muda ``citation_cache_scope`` e impede
  reutilizar a resposta numerada da ordem anterior (frio→quente→reordenado).
"""

import json
import sqlite3
import uuid
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import database as dbmod
from backend.auth import create_access_token
from backend.orchestration.pre_router import IntentRouting
from backend.routers import chat as chat_router
from backend.tools.base import ToolResult  # noqa: F401  (paridade de imports com os fakes)
from backend.web_search.formatter import (
    build_canonical_sources,
    citation_cache_scope,
    format_search_results,
)


# ── formatter: ordem, duplicadas e descartadas ────────────────────────────────

def test_formatter_discarded_and_duplicate_sources_never_reach_body():
    results = [
        {"url": "https://example.org/fonte", "title": "Fonte A", "snippet": "snip A"},
        {"url": "http://localhost:8000/admin", "title": "Local", "snippet": "segredo"},
        {"url": "https://user:pass@example.org/cred", "title": "Cred", "snippet": "credencial"},
        {"url": "https://example.org/fonte", "title": "Fonte A dup", "snippet": "snip A2"},
    ]
    pages = [{
        "url": "http://127.0.0.1:9000/internal", "title": "Interna",
        "text_sample": "texto interno",
        "articles": [
            {"url": "https://example.org/artigo", "title": "Artigo", "excerpt": "resumo"},
            {"url": "http://192.168.0.10/x", "title": "Privado", "excerpt": "não entra"},
        ],
        "tables": [],
    }, {
        "url": "http://10.0.0.5/x", "title": "SemArtigo",
        "text_sample": "texto interno", "articles": [], "tables": [],
    }]
    canonical = build_canonical_sources(results, pages)
    assert [(s["index"], s["url"]) for s in canonical] == [
        (1, "https://example.org/artigo"),
        (2, "https://example.org/fonte"),
    ]

    out = format_search_results(results, "fato atual sintético", scraped_pages=pages, canonical_sources=canonical)
    # Descartadas: nem URL nem marcador forjado.
    for leaked in ("localhost", "127.0.0.1", "user:pass", "192.168.0.10", "[Fonte]", "Fonte A dup"):
        assert leaked not in out, leaked
    # Canônicas: índice do mapa, uma única vez cada.
    assert '[1] "Artigo"' in out
    assert "[2] Fonte A" in out
    assert out.count("Fonte: https://example.org/fonte") == 1
    # Página descartada sem artigos mantém o conteúdo lido, sem a URL.
    assert "10.0.0.5" not in out
    assert "texto interno" in out


def test_formatter_all_discarded_returns_empty():
    out = format_search_results(
        [{"url": "http://localhost:8000/x", "title": "L", "snippet": "s"}], "q",
    )
    assert out == ""


# ── cache: reordenar fontes invalida a numeração reutilizável ─────────────────

@pytest.mark.asyncio
async def test_cache_reordered_sources_do_not_reuse_numbered_response():
    from backend.cache.manager import cache_manager

    await dbmod.init_db()
    model_id = f"fake/citation-{uuid.uuid4().hex[:8]}"
    user_id = f"cit-{uuid.uuid4().hex[:8]}"

    def messages_for(sources):
        body = format_search_results(
            [{"url": s["url"], "title": s["title"], "snippet": s["snippet"]} for s in sources],
            "fato atual sintético",
            canonical_sources=sources,
        )
        return [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": f"{body}\n\n---\n\nQual foi o fato atual?"},
        ]

    rows = [
        {"title": "Fonte A", "url": "https://example.org/a", "snippet": "evidência A"},
        {"title": "Fonte B", "url": "https://example.org/b", "snippet": "evidência B"},
    ]
    sources_ab = build_canonical_sources(rows)
    sources_ba = build_canonical_sources(rows[::-1])
    fp_ab = f"base:web-citations:{citation_cache_scope(sources_ab)}"
    fp_ba = f"base:web-citations:{citation_cache_scope(sources_ba)}"
    assert fp_ab != fp_ba

    msgs_ab = messages_for(sources_ab)
    msgs_ba = messages_for(sources_ba)

    # Frio: nada gravado ainda.
    assert await cache_manager.get(model_id, msgs_ab, context_fingerprint=fp_ab, user_id=user_id) is None

    await cache_manager.set(
        model_id, msgs_ab, "Resposta com [1] e [2].",
        context_fingerprint=fp_ab, user_id=user_id,
    )

    # Quente com a mesma ordem/fontes: reutiliza a mesma numeração.
    hit = await cache_manager.get(model_id, msgs_ab, context_fingerprint=fp_ab, user_id=user_id)
    assert hit is not None and hit.response == "Resposta com [1] e [2]."

    # Ordem trocada: nem exact (mensagens diferem) nem semântico (escopo difere).
    assert await cache_manager.get(model_id, msgs_ba, context_fingerprint=fp_ba, user_id=user_id) is None


# ── caminho WS: modelo → streaming → persistência → reabertura ───────────────

@pytest.fixture
async def ws_env(monkeypatch):
    await dbmod.init_db()
    chat_router._user_sockets.clear()
    user_id = f"cit-{uuid.uuid4().hex[:8]}"
    db = await dbmod.get_db()
    try:
        await db.execute(
            "INSERT INTO users (id, username, password_hash, role) VALUES (?, ?, 'x', 'user')",
            (user_id, user_id),
        )
        await db.commit()
    finally:
        await db.close()

    calls = {"provider": 0, "web": 0}
    captured: list[dict] = []

    answer = (
        "Fato um [1], fato três [3](https://errada.example/x), inválido [9](https://example.org/a), "
        "código `[1](https://code.example/)` e número comum 42."
    )

    async def fake_resolve_and_stream(ws, db_, conversation_id, uid, model_id, provider_id, history, *args, **kwargs):
        calls["provider"] += 1
        captured.append({"history": history})
        await ws.send_json({"type": "stream_start", "conversation_id": conversation_id})
        await ws.send_json({"type": "token", "content": answer})
        return answer, None, model_id, provider_id

    async def fake_triage(*args, **kwargs):
        return IntentRouting(
            intent_tier="specific_lookup",
            reasoning_effort="medium",
            needs_web_search=True,
            search_queries=["fato atual sintético"],
            strict_constraints=[],
            mode_status_pt="",
            triage_source="heuristic_rules",
            latency_ms=0.0,
        )

    async def fake_get_web_search_config(db_):
        return {"enabled": True, "heuristic_enabled": True, "heuristic_sensitivity": "medium"}

    async def fake_web(*args, **kwargs):
        calls["web"] += 1
        return {
            # Resultados fora da ordem final: B antes de A.
            "search_results": [
                {"url": "https://example.org/b", "title": "Fonte B", "snippet": "evidência B"},
                {"url": "https://example.org/a", "title": "Fonte A", "snippet": "evidência A"},
                {"url": "https://example.org/b", "title": "Fonte B dup", "snippet": "evidência B repetida"},
            ],
            "scraped_pages": [{
                "url": "https://example.org/lida", "title": "Página lida",
                "text_sample": "conteúdo lido",
                "articles": [{"url": "https://example.org/artigo", "title": "Artigo", "excerpt": "resumo"}],
                "tables": [],
            }],
            "executed_queries": ["fato atual sintético"],
            "metrics": {"results_returned": 3},
        }

    monkeypatch.setattr(chat_router, "resolve_and_stream", fake_resolve_and_stream)
    monkeypatch.setattr("backend.orchestration.pre_router.run_pre_router_triage", fake_triage)
    monkeypatch.setattr(chat_router, "get_web_search_config", fake_get_web_search_config)
    monkeypatch.setattr(chat_router, "execute_agentic_search", fake_web)
    monkeypatch.setattr(chat_router, "run_post_turn_indexing", AsyncMock(), raising=False)

    yield {"user_id": user_id, "calls": calls, "captured": captured, "answer": answer}
    chat_router._user_sockets.clear()


def _wait_no_aiosqlite_threads(timeout=10.0):
    import threading
    import time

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


def test_ws_citation_indices_consistent_across_stream_persistence_and_reopen(ws_env):
    from backend.routers import conversations as conv_router

    token = create_access_token(ws_env["user_id"], ws_env["user_id"], "user")
    app = FastAPI()
    app.include_router(chat_router.router)
    app.include_router(conv_router.router)

    payload = {
        "request_id": f"cit-req-{uuid.uuid4().hex[:10]}",
        "turn_id": f"cit-turn-{uuid.uuid4().hex[:10]}",
        "conversation_id": None,
        "message": "Qual foi o fato atual sintético?",
        "model_id": "fake/model",
        "provider_id": "fake",
        "use_memory": False,
        "fusion": False,
        "web_search_mode": "on",
        "web_search": True,
    }
    with TestClient(app) as client:
        with client.websocket_connect(f"/ws/chat?token={token}") as ws:
            assert ws.receive_json() == {"type": "ready"}
            ws.send_json(payload)
            frames = []
            for _ in range(120):
                frame = ws.receive_json()
                frames.append(frame)
                if frame.get("type") == "stream_end":
                    break
        _wait_no_aiosqlite_threads()

        # Reabertura pelo histórico (GET), como um reload da UI.
        conv_id = frames[-1].get("conversation_id")
        assert conv_id
        res = client.get(
            f"/api/conversations/{conv_id}",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert res.status_code == 200, res.text
        items = res.json()["messages"] if isinstance(res.json(), dict) else res.json()

    terminals = [f for f in frames if f.get("type") == "stream_end"]
    assert len(terminals) == 1 and terminals[0].get("outcome") == "success", frames
    assert ws_env["calls"] == {"provider": 1, "web": 1}

    expected_urls = [
        "https://example.org/lida",     # [1] página do Deep Reader
        "https://example.org/artigo",   # [2] artigo da página
        "https://example.org/b",        # [3] resultado B (primeiro da busca)
        "https://example.org/a",        # [4] resultado A
    ]

    # 1) Contexto efetivamente enviado ao modelo: mesmos índices/URLs.
    #    (ws_env já encerrou o socket; histórico capturado no fake.)
    user_text = next(
        m["content"] for m in ws_env["captured"][0]["history"] if m.get("role") == "user"
    )
    assert "Página: [1] https://example.org/lida" in user_text
    assert "[3] Fonte B" in user_text
    assert "Fonte B dup" not in user_text
    assert "Fonte: https://example.org/a" in user_text

    # 2) Streaming: stream_end carrega as fontes na ordem canônica 1..N.
    streamed_sources = terminals[0].get("web_search_sources") or []
    assert [s.get("url") for s in streamed_sources] == expected_urls
    assert [s.get("index") for s in streamed_sources] == [1, 2, 3, 4]

    # 3) Persistência: a linha do usuário guarda a mesma lista serializada.
    conn = sqlite3.connect(f"file:{dbmod.DB_PATH}?mode=ro", uri=True, timeout=5.0)
    try:
        row = conn.execute(
            "SELECT web_search_sources FROM messages WHERE conversation_id = ? AND role = 'user' "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (conv_id,),
        ).fetchone()
    finally:
        conn.close()
    persisted = json.loads(row[0])
    assert [s.get("url") for s in persisted] == expected_urls
    assert [s.get("index") for s in persisted] == [1, 2, 3, 4]

    # 4) Reabertura: a resposta do assistente mantém conteúdo (com [9] cru,
    #    que a UI deixa sem link) e recebe as mesmas fontes, na mesma ordem.
    assistant = [m for m in items if m.get("role") == "assistant"][-1]
    assert assistant.get("content") == ws_env["answer"]
    assert [s.get("url") for s in (assistant.get("web_search_sources") or [])] == expected_urls
    assert [s.get("index") for s in (assistant.get("web_search_sources") or [])] == [1, 2, 3, 4]
