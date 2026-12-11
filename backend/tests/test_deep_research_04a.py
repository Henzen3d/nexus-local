"""Testes do corte 04A — pesquisa aprofundada ponta a ponta pela API.

Usa SQLite descartável (conftest), TestClient com app isolada e fakes offline
de busca/leitura/modelo. Nenhum acesso à rede ou ao banco real.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import uuid

import aiosqlite
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import database as dbmod
from backend import deep_research as svc
from backend.auth import create_access_token
from backend.routers.deep_research import router as deep_research_router


@pytest.fixture()
def research_client(monkeypatch):
    monkeypatch.setattr(svc, "AUTO_EXECUTE", False)
    for key in list(__import__("os").environ):
        if key.startswith("DEEP_RESEARCH_"):
            monkeypatch.delenv(key, raising=False)
    app = FastAPI()
    app.include_router(deep_research_router)
    return TestClient(app)


def _suffix() -> str:
    return uuid.uuid4().hex[:8]


def _auth(user_id: str) -> dict[str, str]:
    token = create_access_token(user_id, user_id, "user")
    return {"Authorization": f"Bearer {token}"}


async def _seed_user(user_id: str, *, enabled: bool = True, meta: dict[str, str] | None = None) -> None:
    await dbmod.init_db()
    db = await dbmod.get_db()
    try:
        await db.execute(
            "INSERT INTO users (id, username, password_hash, role) VALUES (?, ?, 'x', 'user')",
            (user_id, user_id),
        )
        values = {"deep_research_enabled": "true" if enabled else "false"}
        values.update(meta or {})
        for key, value in values.items():
            await db.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )
        await db.commit()
    finally:
        await db.close()


async def _set_meta(values: dict[str, str]) -> None:
    async with aiosqlite.connect(dbmod.DB_PATH) as db:
        for key, value in values.items():
            await db.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )
        await db.commit()


def _create_draft(client: TestClient, user_id: str, **overrides):
    payload = {
        "objective": "Comparar capital e população de Paris",
        "questions": [
            "Qual é o capital da França?",
            "Qual é a população de Paris?",
        ],
        "scope": "Fontes públicas recentes em inglês e português",
        "allowed_domains": [],
    }
    payload.update(overrides)
    return client.post("/api/deep-research/plans", json=payload, headers=_auth(user_id))


def _start(client: TestClient, user_id: str, job_id: str, revision: int = 1, key: str = "start-1"):
    return client.post(
        f"/api/deep-research/plans/{job_id}/start",
        json={"revision": revision, "idempotency_key": key},
        headers=_auth(user_id),
    )


# ── flag, edição, idempotência e isolamento ─────────────────────────────────

@pytest.mark.asyncio
async def test_flag_desligada_bloqueia_entradas_mas_preserva_consulta_e_cancelamento(research_client):
    user_id = f"dr-flag-{_suffix()}"
    await _seed_user(user_id, enabled=False)

    blocked = _create_draft(research_client, user_id)
    assert blocked.status_code == 403
    assert blocked.json()["detail"] == "deep_research_disabled"

    await _set_meta({"deep_research_enabled": "true"})
    created = _create_draft(research_client, user_id)
    assert created.status_code == 201
    job_id = created.json()["id"]
    second = _create_draft(research_client, user_id, objective="Segundo rascunho")
    second_id = second.json()["id"]
    other_draft = f"dr-flag-other-{_suffix()}"

    started = _start(research_client, user_id, job_id)
    assert started.status_code == 202

    await _set_meta({"deep_research_enabled": "false"})
    assert _create_draft(research_client, user_id).status_code == 403
    patch = research_client.patch(
        f"/api/deep-research/plans/{second_id}",
        json={"scope": "não deve editar"},
        headers=_auth(user_id),
    )
    assert patch.status_code == 403
    assert _start(research_client, user_id, second_id, key="start-off").status_code == 403

    fetched = research_client.get(f"/api/deep-research/plans/{job_id}", headers=_auth(user_id))
    assert fetched.status_code == 200
    assert fetched.json()["status"] == "queued"

    cancelled = research_client.post(f"/api/deep-research/plans/{job_id}/cancel", headers=_auth(user_id))
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled"
    assert cancelled.json()["result"] is None


@pytest.mark.asyncio
async def test_edicao_idempotencia_duas_sessoes_e_isolamento(research_client):
    suffix = _suffix()
    owner = f"dr-owner-{suffix}"
    outsider = f"dr-out-{suffix}"
    await _seed_user(owner)
    await _seed_user(outsider, enabled=False)
    await _set_meta({"deep_research_enabled": "true"})

    created = _create_draft(research_client, owner, allowed_domains=["example.com"])
    assert created.status_code == 201, created.text
    job_id = created.json()["id"]
    assert created.json()["plan"]["revision"] == 1

    bad_domain = _create_draft(research_client, owner, allowed_domains=["localhost"])
    assert bad_domain.status_code == 422

    edited = research_client.patch(
        f"/api/deep-research/plans/{job_id}",
        json={"scope": "Escopo ajustado", "revision": 1},
        headers=_auth(owner),
    )
    assert edited.status_code == 200, edited.text
    assert edited.json()["plan"]["revision"] == 2
    assert edited.json()["plan"]["scope"] == "Escopo ajustado"

    stale = research_client.patch(
        f"/api/deep-research/plans/{job_id}",
        json={"scope": "tarde demais", "revision": 1},
        headers=_auth(owner),
    )
    assert stale.status_code == 409

    wrong_revision = _start(research_client, owner, job_id, revision=1, key="boot")
    assert wrong_revision.status_code == 409

    # Segunda sessão do mesmo dono (novo token) repete o mesmo pedido.
    first = _start(research_client, owner, job_id, revision=2, key="boot")
    assert first.status_code == 202
    replay = _start(research_client, owner, job_id, revision=2, key="boot")
    assert replay.status_code == 200
    assert replay.json()["id"] == first.json()["id"] == job_id
    assert replay.json()["frozen_plan"]["revision"] == 2
    assert replay.json()["deadline_at"] == first.json()["deadline_at"]
    assert replay.json()["budget"]["limits"]["max_rounds"] == 3
    assert replay.json()["budget"]["limits"]["max_queries"] == 8
    assert replay.json()["budget"]["limits"]["max_urls"] == 12
    assert replay.json()["budget"]["limits"]["total_seconds"] == 120

    different_key = _start(research_client, owner, job_id, revision=2, key="boot-2")
    assert different_key.status_code == 409

    frozen_edit = research_client.patch(
        f"/api/deep-research/plans/{job_id}",
        json={"scope": "congelado"},
        headers=_auth(owner),
    )
    assert frozen_edit.status_code == 409

    for response in (
        research_client.get(f"/api/deep-research/plans/{job_id}", headers=_auth(outsider)),
        research_client.patch(f"/api/deep-research/plans/{job_id}", json={"scope": "x"}, headers=_auth(outsider)),
        _start(research_client, outsider, job_id, revision=2, key="boot"),
        research_client.post(f"/api/deep-research/plans/{job_id}/cancel", headers=_auth(outsider)),
    ):
        assert response.status_code == 404

    # Um único job ativo por usuário.
    second = _create_draft(research_client, owner, objective="Outra pesquisa")
    second_id = second.json()["id"]
    conflict = _start(research_client, owner, second_id, revision=1, key="second")
    assert conflict.status_code == 409
    assert conflict.json()["detail"] == "active_research_exists"

    cancelled = research_client.post(f"/api/deep-research/plans/{job_id}/cancel", headers=_auth(owner))
    assert cancelled.status_code == 200
    assert _start(research_client, owner, second_id, revision=1, key="second").status_code == 202


@pytest.mark.asyncio
async def test_referencia_fora_do_escopo_retorna_404(research_client):
    suffix = _suffix()
    owner = f"dr-ref-{suffix}"
    outsider = f"dr-ref-out-{suffix}"
    await _seed_user(owner)
    await _seed_user(outsider, enabled=False)
    await _set_meta({"deep_research_enabled": "true"})

    db = await dbmod.get_db()
    try:
        conv_id = f"dr-conv-out-{suffix}"
        await db.execute(
            "INSERT INTO conversations (id, user_id, title) VALUES (?, ?, 'alheia')",
            (conv_id, outsider),
        )
        await db.commit()
    finally:
        await db.close()

    response = _create_draft(research_client, owner, conversation_id=conv_id)
    assert response.status_code == 404
    assert _create_draft(research_client, owner, conversation_id=f"dr-conv-x-{suffix}").status_code == 404


# ── execução, cobertura, limites e modelo ────────────────────────────────────

def _install_paris_fakes(monkeypatch, *, model_text: str = "Paris tem valor confirmado [1]."):
    queries: list[str] = []
    reads: list[str] = []

    async def fake_search(query, timeout_s=None, max_results=None):
        queries.append(query)
        lowered = query.lower()
        if "comparação" in lowered or "fontes oficiais" in lowered:
            return [{
                "title": "Fonte oficial população Paris",
                "snippet": "A população de Paris é 10 milhões de habitantes segundo fonte oficial.",
                "url": "https://example.com/paris-population-official",
            }]
        return [
            {
                "title": "Capital da França",
                "snippet": "Paris é o capital da França e concentra serviços públicos.",
                "url": "https://example.com/france-capital",
            },
            {
                "title": "População de Paris A",
                "snippet": "A população de Paris é 10 milhões de habitantes.",
                "url": "https://example.com/paris-population-a",
            },
            {
                "title": "População de Paris B",
                "snippet": "A população de Paris é 12 milhões de habitantes.",
                "url": "https://example.com/paris-population-b",
            },
        ]

    async def fake_reader(url, timeout_s=None):
        reads.append(url)
        if "population-a" in url:
            return {"url": url, "title": "População A", "text_sample": "A população de Paris é 10 milhões de habitantes."}
        if "population-b" in url:
            return {"url": url, "title": "População B", "text_sample": "A população de Paris é 12 milhões de habitantes."}
        if "official" in url:
            return {"url": url, "title": "Oficial", "text_sample": "A população de Paris é 10 milhões de habitantes."}
        return {"url": url, "title": "Capital", "text_sample": "Paris é o capital da França."}

    async def fake_model(*, user_id, prompt, max_tokens, timeout_s):
        assert "SEGREDO_MEMORIA" not in prompt
        assert "SEGREDO_CONVERSA" not in prompt
        return {"text": model_text, "model_calls": 1}

    monkeypatch.setattr(svc, "search_provider", fake_search)
    monkeypatch.setattr(svc, "page_reader", fake_reader)
    monkeypatch.setattr(svc, "model_synthesizer", fake_model)
    return queries, reads


@pytest.mark.asyncio
async def test_execucao_fontes_conflitantes_gera_rodada_extra_e_parcial(research_client, monkeypatch):
    user_id = f"dr-exec-{_suffix()}"
    await _seed_user(user_id)
    queries, reads = _install_paris_fakes(monkeypatch)

    db = await dbmod.get_db()
    try:
        conv_id = f"dr-exec-conv-{_suffix()}"
        await db.execute(
            "INSERT INTO conversations (id, user_id, title) VALUES (?, ?, 'conv')",
            (conv_id, user_id),
        )
        await db.execute(
            "INSERT INTO messages (id, conversation_id, role, content) VALUES (?, ?, 'user', 'SEGREDO_CONVERSA')",
            (f"dr-exec-msg-{_suffix()}", conv_id),
        )
        await db.execute(
            """INSERT INTO user_memory (id, user_id, category, fact, fact_key, scope, is_active, status)
               VALUES (?, ?, 'personal', 'SEGREDO_MEMORIA', 'identity.secret', 'global', 1, 'active')""",
            (f"dr-exec-fact-{_suffix()}", user_id),
        )
        await db.commit()
    finally:
        await db.close()

    created = _create_draft(research_client, user_id, conversation_id=conv_id)
    assert created.status_code == 201, created.text
    job_id = created.json()["id"]
    assert _start(research_client, user_id, job_id).status_code == 202

    final = await svc.run_job_by_id(job_id)
    assert final is not None and final["id"] == job_id
    assert final["status"] == "partial"
    assert final["result"] is not None
    assert final["result"]["sources"]
    assert any(g["code"] == "conflicting_sources" for g in final["result"]["gaps"])
    assert final["rounds_used"] == 2
    assert final["queries_used"] <= 8
    assert final["urls_used"] <= 12
    assert len(queries) == final["queries_used"]
    assert len(reads) > 0
    assert all("SEGREDO" not in q for q in queries)
    assert final["result"]["report"] == "Paris tem valor confirmado [1]."
    assert final["model_calls_used"] == 1


@pytest.mark.asyncio
async def test_limites_de_rodadas_consultas_urls_e_tokens(research_client, monkeypatch):
    user_id = f"dr-limits-{_suffix()}"
    await _seed_user(
        user_id,
        meta={
            "deep_research_max_rounds": "2",
            "deep_research_max_queries": "3",
            "deep_research_max_urls": "2",
            "deep_research_max_model_calls": "1",
            "deep_research_max_tokens": "1000",
            "deep_research_total_seconds": "60",
        },
    )
    queries: list[str] = []
    reads: list[str] = []

    async def fake_search(query, timeout_s=None, max_results=None):
        queries.append(query)
        return [
            {
                "title": f"Resultado {idx} capital França população Paris",
                "snippet": "Paris capital França população milhões habitantes resposta sintética.",
                "url": f"https://example.com/r{idx}",
            }
            for idx in range(10)
        ]

    async def fake_reader(url, timeout_s=None):
        reads.append(url)
        return {"url": url, "title": "Página", "text_sample": "Paris capital França população milhões habitantes."}

    async def fake_model(*, user_id, prompt, max_tokens, timeout_s):
        return {"text": "MODELO_GIGANTE " + ("x" * 20000), "model_calls": 1}

    monkeypatch.setattr(svc, "search_provider", fake_search)
    monkeypatch.setattr(svc, "page_reader", fake_reader)
    monkeypatch.setattr(svc, "model_synthesizer", fake_model)

    created = _create_draft(research_client, user_id)
    job_id = created.json()["id"]
    started = _start(research_client, user_id, job_id)
    assert started.status_code == 202
    assert started.json()["budget"]["limits"]["max_queries"] == 3

    final = await svc.run_job_by_id(job_id)
    assert final is not None
    assert final["rounds_used"] <= 2
    assert final["queries_used"] <= 3
    assert final["urls_used"] <= 2
    assert final["model_calls_used"] <= 1
    assert final["tokens_used"] <= 1000
    assert len(queries) <= 3
    assert len(reads) <= 2
    assert "MODELO_GIGANTE" not in (final["result"]["report"] or "")


@pytest.mark.asyncio
async def test_resultados_vazios_falham_sem_relatorio(research_client, monkeypatch):
    user_id = f"dr-empty-{_suffix()}"
    await _seed_user(user_id)

    async def fake_search(query, timeout_s=None, max_results=None):
        return []

    async def fake_reader(url, timeout_s=None):  # pragma: no cover - não deve ser chamado
        raise AssertionError("leitor não deveria ser chamado sem resultados")

    monkeypatch.setattr(svc, "search_provider", fake_search)
    monkeypatch.setattr(svc, "page_reader", fake_reader)
    monkeypatch.setattr(svc, "model_synthesizer", lambda **_kw: None)

    job_id = _create_draft(research_client, user_id).json()["id"]
    assert _start(research_client, user_id, job_id).status_code == 202
    final = await svc.run_job_by_id(job_id)
    assert final is not None and final["status"] == "failed"
    assert final["error_code"] == "no_evidence"
    assert final["result"]["report"] is None
    assert final["result"]["sources"] == []


@pytest.mark.asyncio
async def test_destinos_privados_e_dominios_fora_do_filtro(research_client, monkeypatch):
    user_id = f"dr-private-{_suffix()}"
    await _seed_user(user_id)
    reads: list[str] = []

    async def fake_search(query, timeout_s=None, max_results=None):
        return [
            {"title": "IP privado", "snippet": "Paris capital França", "url": "http://127.0.0.1/admin"},
            {"title": "Localhost", "snippet": "Paris capital França", "url": "http://localhost/admin"},
            {"title": "Metadata", "snippet": "Paris capital França", "url": "http://169.254.169.254/latest"},
            {"title": "Credencial", "snippet": "Paris capital França", "url": "https://user:pass@example.com/secret"},
            {"title": "Fora do domínio", "snippet": "Paris capital França população", "url": "https://other.example.net/paris"},
            {"title": "Redirect privado", "snippet": "Paris capital França população", "url": "https://example.com/redirect"},
            {
                "title": "Capital válida",
                "snippet": "Paris capital França população milhões",
                "url": "https://example.com/paris",
            },
        ]

    async def fake_reader(url, timeout_s=None):
        reads.append(url)
        if url.endswith("/redirect"):
            return {
                "url": "http://169.254.169.254/latest/meta-data",
                "title": "não deve entrar",
                "text_sample": "SEGREDO_REDIRECT",
            }
        return {
            "url": url,
            "title": "Capital válida",
            "text_sample": "Paris capital França população milhões habitantes.",
        }

    monkeypatch.setattr(svc, "search_provider", fake_search)
    monkeypatch.setattr(svc, "page_reader", fake_reader)
    monkeypatch.setattr(svc, "model_synthesizer", lambda **_kw: None)

    job_id = _create_draft(research_client, user_id, allowed_domains=["example.com"]).json()["id"]
    assert _start(research_client, user_id, job_id).status_code == 202
    final = await svc.run_job_by_id(job_id)
    assert final is not None
    assert reads
    assert all(url.startswith("https://example.com/") for url in reads)
    urls = [s["url"] for s in final["result"]["sources"]]
    assert urls == ["https://example.com/paris"]
    assert "169.254" not in str(urls)
    assert "SEGREDO_REDIRECT" not in str(final["result"])


# ── restart, lease vencido, cancelamento concorrente e remoção de vínculo ───

@pytest.mark.asyncio
async def test_restart_reenfileira_lease_preservando_deadline(research_client, monkeypatch):
    user_id = f"dr-restart-{_suffix()}"
    await _seed_user(user_id)
    _install_paris_fakes(monkeypatch)

    job_id = _create_draft(research_client, user_id).json()["id"]
    started = _start(research_client, user_id, job_id)
    assert started.status_code == 202
    deadline = started.json()["deadline_at"]

    claimed = await svc.claim_job_by_id(job_id, lease_owner="old-worker")
    assert claimed is not None and claimed["status"] == "running"
    async with aiosqlite.connect(dbmod.DB_PATH) as db:
        await db.execute(
            "UPDATE deep_research_jobs SET lease_expires_at = '2000-01-01 00:00:00' WHERE id = ?",
            (job_id,),
        )
        await db.commit()

    recovered = await svc.recover_interrupted_jobs()
    assert recovered >= 1
    after = await svc.get_job(user_id, job_id)
    assert after["status"] == "queued"
    assert after["deadline_at"] == deadline
    assert after["lease_owner"] is None
    assert after["result"] is None

    # O DB da suíte é compartilhado: isola o claim global neste job específico.
    async with aiosqlite.connect(dbmod.DB_PATH) as db:
        await db.execute(
            "UPDATE deep_research_jobs SET status = 'cancelled' WHERE id != ? AND status = 'queued'",
            (job_id,),
        )
        await db.commit()
    final = await svc.process_next_job()
    assert final is not None and final["id"] == job_id
    assert final["status"] in ("completed", "partial")
    assert final["deadline_at"] == deadline


@pytest.mark.asyncio
async def test_lease_vencido_nao_publica_resultado(research_client, monkeypatch):
    user_id = f"dr-lease-{_suffix()}"
    await _seed_user(user_id)

    async def fake_search(query, timeout_s=None, max_results=None):
        return [{
            "title": "Capital",
            "snippet": "Paris capital França população milhões",
            "url": "https://example.com/paris",
        }]

    async def fake_reader(url, timeout_s=None):
        async with aiosqlite.connect(dbmod.DB_PATH) as db:
            await db.execute(
                "UPDATE deep_research_jobs SET lease_expires_at = '2000-01-01 00:00:00' WHERE user_id = ?",
                (user_id,),
            )
            await db.commit()
        return {"url": url, "title": "Capital", "text_sample": "Paris capital França população milhões."}

    monkeypatch.setattr(svc, "search_provider", fake_search)
    monkeypatch.setattr(svc, "page_reader", fake_reader)
    monkeypatch.setattr(svc, "model_synthesizer", lambda **_kw: None)

    job_id = _create_draft(research_client, user_id).json()["id"]
    assert _start(research_client, user_id, job_id).status_code == 202
    claimed = await svc.claim_job_by_id(job_id, lease_owner="expiring-worker")
    assert claimed is not None
    await svc.execute_claimed_job(claimed, "expiring-worker")

    discarded = await svc.get_job(user_id, job_id)
    assert discarded["status"] == "running"
    assert discarded["result"] is None

    await svc.recover_interrupted_jobs()
    assert (await svc.get_job(user_id, job_id))["status"] == "queued"


@pytest.mark.asyncio
async def test_cancelamento_concorrente_vence_a_publicacao(research_client, monkeypatch):
    user_id = f"dr-cancel-{_suffix()}"
    await _seed_user(user_id)
    release_reader = asyncio.Event()

    async def fake_search(query, timeout_s=None, max_results=None):
        return [{
            "title": "Capital",
            "snippet": "Paris capital França população milhões",
            "url": "https://example.com/paris",
        }]

    async def fake_reader(url, timeout_s=None):
        await release_reader.wait()
        return {"url": url, "title": "Capital", "text_sample": "Paris capital França população milhões."}

    monkeypatch.setattr(svc, "search_provider", fake_search)
    monkeypatch.setattr(svc, "page_reader", fake_reader)
    monkeypatch.setattr(svc, "model_synthesizer", lambda **_kw: None)

    job_id = _create_draft(research_client, user_id).json()["id"]
    assert _start(research_client, user_id, job_id).status_code == 202
    claimed = await svc.claim_job_by_id(job_id, lease_owner="cancel-worker")
    assert claimed is not None

    execution = asyncio.create_task(svc.execute_claimed_job(claimed, "cancel-worker"))
    await asyncio.sleep(0.05)
    cancelled = await svc.cancel_job(user_id, job_id)
    assert cancelled["status"] == "cancelled"
    release_reader.set()
    await execution

    final = await svc.get_job(user_id, job_id)
    assert final["status"] == "cancelled"
    assert final["result"] is None


@pytest.mark.asyncio
async def test_remocao_de_conversa_e_projeto_nao_perde_autorizacao(research_client, monkeypatch):
    suffix = _suffix()
    user_id = f"dr-unlink-{suffix}"
    await _seed_user(user_id)
    _install_paris_fakes(monkeypatch)

    conv_id = f"dr-unlink-conv-{suffix}"
    proj_id = f"dr-unlink-proj-{suffix}"
    db = await dbmod.get_db()
    try:
        await db.execute("INSERT INTO projects (id, user_id, name) VALUES (?, ?, 'P')", (proj_id, user_id))
        await db.execute(
            "INSERT INTO conversations (id, user_id, title, project_id) VALUES (?, ?, 'C', ?)",
            (conv_id, user_id, proj_id),
        )
        await db.commit()
    finally:
        await db.close()

    created = _create_draft(research_client, user_id, conversation_id=conv_id, project_id=proj_id)
    assert created.status_code == 201, created.text
    job_id = created.json()["id"]
    assert _start(research_client, user_id, job_id).status_code == 202

    db = await dbmod.get_db()
    try:
        await db.execute("DELETE FROM conversations WHERE id = ?", (conv_id,))
        await db.execute("DELETE FROM projects WHERE id = ?", (proj_id,))
        await db.commit()
    finally:
        await db.close()

    final = await svc.run_job_by_id(job_id)
    assert final is not None and final["id"] == job_id
    assert final["status"] in ("completed", "partial")
    fetched = research_client.get(f"/api/deep-research/plans/{job_id}", headers=_auth(user_id))
    assert fetched.status_code == 200


@pytest.mark.asyncio
async def test_worker_dedicado_nao_espera_turno_de_chat(research_client, monkeypatch):
    user_id = f"dr-parallel-{_suffix()}"
    await _seed_user(user_id)
    _install_paris_fakes(monkeypatch)

    from backend.orchestration import background_jobs as bg_mod

    monkeypatch.setattr(bg_mod, "has_active_chat_turns", lambda: True)
    job_id = _create_draft(research_client, user_id).json()["id"]
    assert _start(research_client, user_id, job_id).status_code == 202

    async def fake_chat_turn() -> str:
        await asyncio.sleep(0.05)
        return "chat-ok"

    chat_task = asyncio.create_task(fake_chat_turn())
    final = await svc.run_job_by_id(job_id)
    assert await chat_task == "chat-ok"
    assert final is not None and final["status"] in ("completed", "partial")


@pytest.mark.asyncio
async def test_migracao_legada_cria_tabela_e_indices():
    async with aiosqlite.connect(dbmod.DB_PATH) as db:
        await db.execute("DROP TABLE IF EXISTS deep_research_jobs")
        await db.commit()
    await dbmod.init_db()
    conn = sqlite3.connect(f"file:{dbmod.DB_PATH}?mode=ro", uri=True)
    try:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(deep_research_jobs)")}
        indexes = {row[1] for row in conn.execute("PRAGMA index_list(deep_research_jobs)")}
    finally:
        conn.close()
    assert {"user_id", "status", "lease_owner", "lease_expires_at", "deadline_at", "frozen_plan_json", "result_json"} <= columns
    assert "idx_deep_research_user_idempotency" in indexes
    assert "idx_deep_research_one_active_user" in indexes


# ── Regressões pós-revisão 04A: retomada, reserva da síntese, citações, filtro ─

async def _cancel_other_queued(job_id: str) -> None:
    """O DB da suíte é compartilhado: isola claims globais neste job específico."""
    async with aiosqlite.connect(dbmod.DB_PATH) as db:
        await db.execute(
            "UPDATE deep_research_jobs SET status = 'cancelled' WHERE id != ? AND status = 'queued'",
            (job_id,),
        )
        await db.commit()


@pytest.mark.asyncio
async def test_retomada_com_orcamento_esgotado_finaliza_da_evidencia_persistida(research_client, monkeypatch):
    user_id = f"dr-resume-{_suffix()}"
    await _seed_user(user_id)
    search_calls: list[str] = []
    read_calls: list[str] = []

    async def fake_search(query, timeout_s=None, max_results=None):
        search_calls.append(query)
        return []

    async def fake_reader(url, timeout_s=None, allowed_domains=None):
        read_calls.append(url)
        return None

    monkeypatch.setattr(svc, "search_provider", fake_search)
    monkeypatch.setattr(svc, "page_reader", fake_reader)
    monkeypatch.setattr(svc, "model_synthesizer", lambda **_kw: None)

    job_id = _create_draft(research_client, user_id).json()["id"]
    started = _start(research_client, user_id, job_id)
    assert started.status_code == 202
    deadline = started.json()["deadline_at"]

    # Primeira tentativa morreu após registrar 1 fonte e esgotar as consultas.
    progress = {
        "sources": [{
            "index": 1,
            "title": "Capital da França",
            "url": "https://example.com/france-capital",
            "snippet": "Paris é o capital da França.",
            "was_read": True,
        }],
        "gaps": [{
            "code": "uncovered_question",
            "question_index": 1,
            "question": "Qual é a população de Paris?",
            "source_indexes": [],
        }],
        "coverage": [
            {"question_index": 0, "question": "Qual é o capital da França?",
             "covered": True, "supporting_source_indexes": [1],
             "conflicting_source_indexes": [], "matched_terms": ["capital", "frança"]},
            {"question_index": 1, "question": "Qual é a população de Paris?",
             "covered": False, "supporting_source_indexes": [],
             "conflicting_source_indexes": [], "matched_terms": ["paris"]},
        ],
        "rounds": [{
            "round": 1,
            "queries_executed": ["capital França Paris", "população Paris"],
            "urls_read": 1,
            "gaps": ["uncovered_question"],
        }],
        "queries_executed": ["capital França Paris", "população Paris"],
        "read_urls": ["https://example.com/france-capital"],
    }
    async with aiosqlite.connect(dbmod.DB_PATH) as db:
        await db.execute(
            """UPDATE deep_research_jobs
               SET status = 'queued', lease_owner = NULL, lease_expires_at = NULL,
                   rounds_used = 1, queries_used = 8, urls_used = 1,
                   progress_json = ?, result_json = NULL
               WHERE id = ?""",
            (json.dumps(progress, ensure_ascii=False), job_id),
        )
        await db.commit()
    await _cancel_other_queued(job_id)

    final = await svc.run_job_by_id(job_id)
    assert final is not None and final["id"] == job_id
    # Fonte persistida é reaproveitada (não descartada como no_evidence) e,
    # havendo lacuna, o terminal é partial com relatório citando [1].
    assert final["status"] == "partial"
    assert [s["url"] for s in final["result"]["sources"]] == ["https://example.com/france-capital"]
    assert final["result"]["report"] is not None
    assert "[1]" in final["result"]["report"]
    # Prazo original e contadores consumidos preservados; nada novo despachado.
    assert final["deadline_at"] == deadline
    assert final["queries_used"] == 8
    assert final["urls_used"] == 1
    assert 1 <= final["rounds_used"] <= 3
    assert search_calls == []
    assert read_calls == []


@pytest.mark.asyncio
async def test_recuperacao_nao_invalida_lease_novo_de_outro_worker(research_client, monkeypatch):
    user_id = f"dr-snap-{_suffix()}"
    await _seed_user(user_id)
    monkeypatch.setattr(svc, "search_provider", lambda *a, **k: [])
    monkeypatch.setattr(svc, "page_reader", lambda *a, **k: None)
    monkeypatch.setattr(svc, "model_synthesizer", lambda **_kw: None)

    job_id = _create_draft(research_client, user_id).json()["id"]
    assert _start(research_client, user_id, job_id).status_code == 202
    claimed = await svc.claim_job_by_id(job_id, lease_owner="old-worker")
    assert claimed is not None
    async with aiosqlite.connect(dbmod.DB_PATH) as db:
        await db.execute(
            "UPDATE deep_research_jobs SET lease_expires_at = '2000-01-01 00:00:00' WHERE id = ?",
            (job_id,),
        )
        await db.commit()

    # Entre a leitura da recuperação e o UPDATE, outro worker assume o lease.
    original_parse = svc._parse_dt
    swapped: list[bool] = []

    def parse_dt_with_takeover(raw):
        if raw and not swapped:
            swapped.append(True)
            conn = sqlite3.connect(str(dbmod.DB_PATH))
            try:
                conn.execute(
                    "UPDATE deep_research_jobs SET lease_owner = 'new-worker', "
                    "lease_expires_at = '2999-01-01 00:00:00' WHERE id = ?",
                    (job_id,),
                )
                conn.commit()
            finally:
                conn.close()
        return original_parse(raw)

    monkeypatch.setattr(svc, "_parse_dt", parse_dt_with_takeover)
    await svc.recover_interrupted_jobs()
    monkeypatch.undo()

    after = await svc.get_job(user_id, job_id)
    assert swapped == [True]
    assert after["status"] == "running"
    assert after["lease_owner"] == "new-worker"
    assert after["result"] is None


@pytest.mark.asyncio
async def test_cancelamento_antes_da_reserva_da_sintese_nao_chama_modelo(research_client, monkeypatch):
    user_id = f"dr-synthcancel-{_suffix()}"
    await _seed_user(user_id)
    model_calls: list[dict] = []

    async def fake_search(query, timeout_s=None, max_results=None):
        return [{
            "title": "Capital",
            "snippet": "Paris capital França população milhões",
            "url": "https://example.com/paris",
        }]

    async def fake_reader(url, timeout_s=None, allowed_domains=None):
        return {"url": url, "title": "Capital", "text_sample": "Paris capital França população milhões."}

    async def fake_model(**kwargs):
        model_calls.append(kwargs)
        return {"text": "Não deveria ser gerado [1].", "model_calls": 1}

    monkeypatch.setattr(svc, "search_provider", fake_search)
    monkeypatch.setattr(svc, "page_reader", fake_reader)
    monkeypatch.setattr(svc, "model_synthesizer", fake_model)

    job_id = _create_draft(research_client, user_id).json()["id"]
    assert _start(research_client, user_id, job_id).status_code == 202
    claimed = await svc.claim_job_by_id(job_id, lease_owner="synth-cancel-worker")
    assert claimed is not None

    # O cancelamento vence imediatamente antes da reserva da síntese
    # (persistência sem progresso): a reserva não é aceita sob o lease atual.
    original_persist = svc._persist_counters
    cancelled_once: list[bool] = []

    async def cancelling_persist(*args, **kwargs):
        if kwargs.get("progress") is None and not cancelled_once:
            cancelled_once.append(True)
            await svc.cancel_job(user_id, job_id)
        return await original_persist(*args, **kwargs)

    monkeypatch.setattr(svc, "_persist_counters", cancelling_persist)
    await svc.execute_claimed_job(claimed, "synth-cancel-worker")

    assert cancelled_once == [True]
    assert model_calls == []
    final = await svc.get_job(user_id, job_id)
    assert final["status"] == "cancelled"
    assert final["result"] is None
    assert final["model_calls_used"] == 0


@pytest.mark.asyncio
async def test_citacao_invalida_cai_para_relatorio_deterministico(research_client, monkeypatch):
    user_id = f"dr-cite-{_suffix()}"
    await _seed_user(user_id)
    _install_paris_fakes(monkeypatch, model_text="Resposta com citação inventada [99].")

    job_id = _create_draft(research_client, user_id).json()["id"]
    assert _start(research_client, user_id, job_id).status_code == 202
    final = await svc.run_job_by_id(job_id)
    assert final is not None
    assert final["status"] in ("completed", "partial")
    assert final["model_calls_used"] == 1
    assert final["result"] is not None
    assert final["result"]["sources"]
    assert all(1 <= int(s["index"]) <= len(final["result"]["sources"]) for s in final["result"]["sources"])
    report = final["result"]["report"] or ""
    assert "[99]" not in report
    assert "citação inventada" not in report
    assert "[1]" in report


@pytest.mark.asyncio
async def test_filtro_de_dominios_bloqueia_redirect_antes_da_requisicao(monkeypatch):
    from backend.web_search import reader as reader_mod

    requested: list[str] = []

    class _FakeResponse:
        status_code = 302
        encoding = "utf-8"
        headers = {"location": "https://other.example.net/secret"}

        async def aiter_bytes(self):
            yield b""

    class _FakeStreamCtx:
        async def __aenter__(self):
            return _FakeResponse()

        async def __aexit__(self, *exc):
            return False

    class _FakeClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def stream(self, method, url):
            requested.append(str(url))
            return _FakeStreamCtx()

    async def _safe(url):
        return True

    monkeypatch.setattr(reader_mod.httpx, "AsyncClient", _FakeClient)
    monkeypatch.setattr(reader_mod, "is_safe_public_url", _safe)

    # Redirect para fora do filtro: o destino nunca recebe uma chamada.
    result = await reader_mod.fetch_page_content(
        "https://example.com/start", timeout=1.0, allowed_domains=["example.com"]
    )
    assert result is None
    assert requested == ["https://example.com/start"]

    # URL inicial fora do filtro: nenhuma requisição.
    requested.clear()
    result = await reader_mod.fetch_page_content(
        "https://other.example.net/x", timeout=1.0, allowed_domains=["example.com"]
    )
    assert result is None
    assert requested == []


@pytest.mark.asyncio
async def test_interrupcao_no_meio_da_rodada_preserva_primeira_pagina(research_client, monkeypatch):
    """Worker morre durante a 2ª leitura: a filha é encerrada antes de o lease
    voltar, a 1ª página já está checkpointada e a retomada a reaproveita."""
    user_id = f"dr-midround-{_suffix()}"
    await _seed_user(user_id)

    order: list[str] = []
    search_calls: list[str] = []
    reads: list[str] = []
    second_started = asyncio.Event()
    never = asyncio.Event()
    capital_url = "https://example.com/france-capital"
    second_url = "https://example.com/second-page"

    async def fake_search(query, timeout_s=None, max_results=None):
        search_calls.append(query)
        return [
            {
                "title": "Capital da França",
                "snippet": "Paris é o capital da França e a população de Paris é de milhões de habitantes.",
                "url": capital_url,
            },
            {
                "title": "Segunda página",
                "snippet": "conteúdo adicional",
                "url": second_url,
            },
        ]

    async def fake_reader(url, timeout_s=None, allowed_domains=None):
        reads.append(url)
        if url == second_url:
            second_started.set()
            try:
                await never.wait()
            except asyncio.CancelledError:
                order.append("second-read-cancelled")
                raise
            return {"url": url, "title": "Segunda", "text_sample": "não deve chegar"}
        return {
            "url": url,
            "title": "Capital da França",
            "text_sample": "Paris é o capital da França. A população de Paris é de milhões de habitantes.",
        }

    async def fake_model(**kwargs):
        return None

    monkeypatch.setattr(svc, "search_provider", fake_search)
    monkeypatch.setattr(svc, "page_reader", fake_reader)
    monkeypatch.setattr(svc, "model_synthesizer", fake_model)

    original_release = svc._release_lease

    async def recording_release(*args, **kwargs):
        order.append("lease-released")
        return await original_release(*args, **kwargs)

    monkeypatch.setattr(svc, "_release_lease", recording_release)

    job_id = _create_draft(research_client, user_id).json()["id"]
    started = _start(research_client, user_id, job_id)
    assert started.status_code == 202
    deadline = started.json()["deadline_at"]
    claimed = await svc.claim_job_by_id(job_id, lease_owner="dying-worker")
    assert claimed is not None

    worker = asyncio.create_task(svc.execute_claimed_job(claimed, "dying-worker"))
    await asyncio.wait_for(second_started.wait(), timeout=10)
    assert reads[0] == capital_url  # página útil foi a primeira leitura

    worker.cancel()
    await asyncio.gather(worker, return_exceptions=True)
    assert worker.cancelled()

    # A leitura suspensa encerrou ANTES de o lease ser devolvido.
    assert order.index("second-read-cancelled") < order.index("lease-released")

    after_cancel = await svc.get_job(user_id, job_id)
    assert after_cancel["status"] == "queued"
    assert after_cancel["lease_owner"] is None
    assert after_cancel["deadline_at"] == deadline
    progress = after_cancel.get("progress") or {}
    # Checkpoint após a 1ª leitura: fonte e leitura concluída já persistidas;
    # a 2ª leitura é só reserva contada (urls_used), não conclusão.
    assert capital_url in [s.get("url") for s in progress.get("sources") or []]
    assert capital_url in (progress.get("read_urls") or [])
    assert second_url not in (progress.get("read_urls") or [])
    assert after_cancel["urls_used"] == 2
    queries_at_cancel = after_cancel["queries_used"]
    searches_at_cancel = len(search_calls)
    reads_at_cancel = list(reads)

    await _cancel_other_queued(job_id)
    final = await svc.run_job_by_id(job_id)
    assert final is not None and final["id"] == job_id
    # A primeira fonte sobrevive no relatório final, sem nova leitura dela,
    # sem repetir buscas concluídas e sem estourar o orçamento de URLs.
    assert final["status"] in ("completed", "partial")
    assert capital_url in [s["url"] for s in final["result"]["sources"]]
    report = final["result"]["report"] or ""
    assert "capital da França" in report
    assert final["deadline_at"] == deadline
    assert len(search_calls) == searches_at_cancel
    assert capital_url not in reads[len(reads_at_cancel):]
    assert final["urls_used"] <= 12
    assert final["queries_used"] == queries_at_cancel


@pytest.mark.asyncio
async def test_interrupcao_apos_vencimento_terminaliza_e_libera_usuario(research_client, monkeypatch):
    """Prazo vencido no encerramento: o job terminaliza do progresso gravado
    (partial com evidência) e o usuário pode iniciar outra pesquisa em seguida,
    sem reiniciar o app nem aguardar recuperação."""
    user_id = f"dr-expire-{_suffix()}"
    await _seed_user(user_id)
    order: list[str] = []
    reads: list[str] = []
    second_started = asyncio.Event()
    never = asyncio.Event()
    capital_url = "https://example.com/france-capital"
    second_url = "https://example.com/second-page"

    async def fake_search(query, timeout_s=None, max_results=None):
        return [
            {
                "title": "Capital da França",
                "snippet": "Paris é o capital da França e a população de Paris é de milhões de habitantes.",
                "url": capital_url,
            },
            {"title": "Segunda página", "snippet": "conteúdo adicional", "url": second_url},
        ]

    async def fake_reader(url, timeout_s=None, allowed_domains=None):
        reads.append(url)
        if url == second_url:
            second_started.set()
            try:
                await never.wait()
            except asyncio.CancelledError:
                order.append("second-read-cancelled")
                raise
        return {
            "url": url,
            "title": "Capital da França",
            "text_sample": "Paris é o capital da França. A população de Paris é de milhões de habitantes.",
        }

    monkeypatch.setattr(svc, "search_provider", fake_search)
    monkeypatch.setattr(svc, "page_reader", fake_reader)
    monkeypatch.setattr(svc, "model_synthesizer", lambda **_kw: None)

    original_release = svc._release_lease

    async def recording_release(*args, **kwargs):
        order.append("lease-released")
        return await original_release(*args, **kwargs)

    monkeypatch.setattr(svc, "_release_lease", recording_release)

    job_id = _create_draft(research_client, user_id).json()["id"]
    assert _start(research_client, user_id, job_id).status_code == 202
    claimed = await svc.claim_job_by_id(job_id, lease_owner="dying-worker")
    assert claimed is not None

    worker = asyncio.create_task(svc.execute_claimed_job(claimed, "dying-worker"))
    await asyncio.wait_for(second_started.wait(), timeout=10)
    # O prazo vence com a 2ª leitura em andamento; então o worker é encerrado.
    async with aiosqlite.connect(dbmod.DB_PATH) as db:
        await db.execute(
            "UPDATE deep_research_jobs SET deadline_at = '2000-01-01 00:00:00' WHERE id = ?",
            (job_id,),
        )
        await db.commit()
    worker.cancel()
    await asyncio.gather(worker, return_exceptions=True)
    assert worker.cancelled()
    assert order.index("second-read-cancelled") < order.index("lease-released")

    terminal = await svc.get_job(user_id, job_id)
    assert terminal["status"] == "partial"
    assert terminal["lease_owner"] is None
    assert terminal["completed_at"] is not None
    assert terminal["result"] is not None
    assert capital_url in [s["url"] for s in terminal["result"]["sources"]]
    assert "capital da França" in (terminal["result"]["report"] or "")

    # A vaga de pesquisa ativa foi liberada no ato: nova pesquisa inicia já,
    # sem restart e sem depender de uma volta da recuperação periódica.
    second_id = _create_draft(research_client, user_id, objective="Pesquisa seguinte").json()["id"]
    restarted = _start(research_client, user_id, second_id, key="start-next")
    assert restarted.status_code == 202
    await svc.cancel_job(user_id, second_id)


@pytest.mark.asyncio
async def test_orfao_running_sem_lease_e_terminalizado_pela_recuperacao(research_client, monkeypatch):
    """Legado do encerramento antigo (running, lease limpo, prazo vencido):
    a recuperação periódica enxerga o órfão e o terminaliza (failed sem
    evidência), liberando o usuário; com prazo futuro, recolhe para queued."""
    user_id = f"dr-orphan-{_suffix()}"
    await _seed_user(user_id)
    monkeypatch.setattr(svc, "search_provider", lambda *a, **k: [])
    monkeypatch.setattr(svc, "page_reader", lambda *a, **k: None)
    monkeypatch.setattr(svc, "model_synthesizer", lambda **_kw: None)

    job_id = _create_draft(research_client, user_id).json()["id"]
    assert _start(research_client, user_id, job_id).status_code == 202

    # Estado órfão deixado pela devolução antiga: running, sem lease, vencido.
    async with aiosqlite.connect(dbmod.DB_PATH) as db:
        await db.execute(
            """UPDATE deep_research_jobs
               SET status = 'running', lease_owner = NULL, lease_expires_at = NULL,
                   deadline_at = '2000-01-01 00:00:00'
               WHERE id = ?""",
            (job_id,),
        )
        await db.commit()

    recovered = await svc.recover_interrupted_jobs()
    assert recovered >= 1
    terminal = await svc.get_job(user_id, job_id)
    assert terminal["status"] == "failed"
    assert terminal["error_code"] == "no_evidence"
    assert terminal["lease_owner"] is None

    # Usuário liberado para uma nova pesquisa; órfão com prazo futuro volta
    # para queued (retomada), não terminaliza.
    second_id = _create_draft(research_client, user_id, objective="Outra").json()["id"]
    assert _start(research_client, user_id, second_id, key="orphan-next").status_code == 202
    claimed2 = await svc.claim_job_by_id(second_id, lease_owner="temporary-worker")
    assert claimed2 is not None
    async with aiosqlite.connect(dbmod.DB_PATH) as db:
        await db.execute(
            """UPDATE deep_research_jobs
               SET lease_owner = NULL, lease_expires_at = NULL
               WHERE id = ?""",
            (second_id,),
        )
        await db.commit()
    await svc.recover_interrupted_jobs()
    requeued = await svc.get_job(user_id, second_id)
    assert requeued["status"] == "queued"
    assert requeued["result"] is None
    await svc.cancel_job(user_id, second_id)


@pytest.mark.asyncio
async def test_timeout_de_leitura_conta_concluida_e_proxima_leitura_prossegue(research_client, monkeypatch):
    """Desfecho timeout do run_dispatch: a leitura lenta é encerrada no
    timeout da operação, conta como concluída (sem resultado) e a rodada
    prossegue para a próxima página."""
    user_id = f"dr-dispatch-timeout-{_suffix()}"
    # O DB é compartilhado entre os testes da sessão: metas de limites ficam
    # explícitas para não herdar tetos de outros testes (ex.: max_urls=2).
    await _seed_user(user_id, meta={
        "deep_research_read_timeout_seconds": "1",
        "deep_research_lease_seconds": "30",
        "deep_research_max_rounds": "3",
        "deep_research_max_queries": "8",
        "deep_research_max_urls": "12",
        "deep_research_max_model_calls": "2",
        "deep_research_max_tokens": "8000",
        "deep_research_total_seconds": "120",
    })
    reads: list[str] = []
    slow_cancelled: list[bool] = []
    slow_completed_seen: list[bool] = []
    capital_url = "https://example.com/capital"
    slow_url = "https://example.com/slow"
    third_url = "https://example.com/third"

    async def fake_search(query, timeout_s=None, max_results=None):
        return [
            {
                "title": "Capital",
                "snippet": "Paris capital França população milhões habitantes capital França Paris população",
                "url": capital_url,
            },
            {"title": "Lenta", "snippet": "Paris capital França", "url": slow_url},
            {"title": "Terceira", "snippet": "Paris", "url": third_url},
        ]

    async def fake_reader(url, timeout_s=None, allowed_domains=None):
        reads.append(url)
        if url == slow_url:
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                slow_cancelled.append(True)
                raise
        elif url == third_url:
            # No despacho da 3ª leitura, o checkpoint da lenta (timeout) já
            # foi persistido com a URL em read_urls (concluída, sem resultado).
            async with aiosqlite.connect(dbmod.DB_PATH) as db:
                async with db.execute(
                    "SELECT progress_json FROM deep_research_jobs WHERE id = ?", (job_id,)
                ) as cur:
                    row = await cur.fetchone()
            _prog = json.loads(row[0]) if row and row[0] else {}
            slow_completed_seen.append(slow_url in (_prog.get("read_urls") or []))
            return {"url": url, "title": "Terceira",
                    "text_sample": "Paris capital França população milhões habitantes."}
        return {"url": url, "title": "Capital",
                "text_sample": "Paris capital França população milhões habitantes."}

    async def fake_model(**kwargs):
        return None

    monkeypatch.setattr(svc, "search_provider", fake_search)
    monkeypatch.setattr(svc, "page_reader", fake_reader)
    monkeypatch.setattr(svc, "model_synthesizer", fake_model)

    job_id = _create_draft(research_client, user_id).json()["id"]
    assert _start(research_client, user_id, job_id).status_code == 202
    final = await svc.run_job_by_id(job_id)
    assert final is not None
    assert reads == [capital_url, slow_url, third_url]
    assert slow_cancelled == [True]
    urls = [s["url"] for s in final["result"]["sources"]]
    assert slow_url not in urls
    assert capital_url in urls and third_url in urls
    # Timeout conta como leitura concluída (tentada), diferente de interrupção:
    # já constava em read_urls no checkpoint anterior à 3ª leitura.
    assert slow_completed_seen == [True]


@pytest.mark.asyncio
async def test_perda_de_lease_interrompe_leitura_e_nao_marca_concluida(research_client, monkeypatch):
    """Desfecho perda de lease do run_dispatch: o cancelamento vence durante a
    leitura, a filha é encerrada, o job do worker perdedor não conclui a
    operação nem a marca como leitura concluída."""
    user_id = f"dr-dispatch-lease-{_suffix()}"
    await _seed_user(user_id, meta={"deep_research_lease_seconds": "2"})
    reads: list[str] = []
    hang_started = asyncio.Event()
    never = asyncio.Event()
    hang_url = "https://example.com/hanging"

    async def fake_search(query, timeout_s=None, max_results=None):
        return [
            {
                "title": "Capital",
                "snippet": "Paris capital França população milhões habitantes",
                "url": "https://example.com/capital",
            },
            {"title": "Travada", "snippet": "Paris capital", "url": hang_url},
        ]

    async def fake_reader(url, timeout_s=None, allowed_domains=None):
        reads.append(url)
        if url == hang_url:
            hang_started.set()
            await never.wait()
        return {"url": url, "title": "Capital",
                "text_sample": "Paris capital França população milhões habitantes."}

    monkeypatch.setattr(svc, "search_provider", fake_search)
    monkeypatch.setattr(svc, "page_reader", fake_reader)
    monkeypatch.setattr(svc, "model_synthesizer", lambda **_kw: None)

    job_id = _create_draft(research_client, user_id).json()["id"]
    assert _start(research_client, user_id, job_id).status_code == 202
    claimed = await svc.claim_job_by_id(job_id, lease_owner="losing-worker")
    assert claimed is not None

    execution = asyncio.create_task(svc.execute_claimed_job(claimed, "losing-worker"))
    await asyncio.wait_for(hang_started.wait(), timeout=10)
    cancelled = await svc.cancel_job(user_id, job_id)
    assert cancelled["status"] == "cancelled"
    finished = await asyncio.wait_for(execution, timeout=10)
    assert finished["status"] == "cancelled"
    assert finished["result"] is None

    stored = await svc.get_job(user_id, job_id)
    assert stored["status"] == "cancelled"
    progress = stored.get("progress") or {}
    # Reserva contada no orçamento, mas leitura interrompida NÃO é concluída.
    assert stored["urls_used"] >= 2
    assert hang_url not in (progress.get("read_urls") or [])


# ── Corte 04B: endpoint de settings (gate da UI) ─────────────────────────────

_STANDARD_LIMITS = {
    "deep_research_max_rounds": "3",
    "deep_research_max_queries": "8",
    "deep_research_max_urls": "12",
    "deep_research_total_seconds": "120",
    "deep_research_max_model_calls": "2",
    "deep_research_max_tokens": "8000",
}


async def _restore_dr_meta() -> None:
    await _set_meta({"deep_research_enabled": "true", **_STANDARD_LIMITS})


def test_settings_endpoint_reports_enabled_and_limits(research_client):
    user_id = f"user-settings-on-{_suffix()}"
    asyncio.run(_seed_user(user_id, enabled=True, meta=dict(_STANDARD_LIMITS)))
    try:
        resp = research_client.get("/api/deep-research/settings", headers=_auth(user_id))
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["enabled"] is True
        assert body["limits"]["max_rounds"] == 3
        assert body["limits"]["max_queries"] == 8
        assert body["limits"]["max_urls"] == 12
        assert body["limits"]["total_seconds"] == 120
    finally:
        asyncio.run(_restore_dr_meta())


def test_settings_endpoint_reports_disabled(research_client):
    user_id = f"user-settings-off-{_suffix()}"
    asyncio.run(_seed_user(user_id, enabled=False, meta=dict(_STANDARD_LIMITS)))
    try:
        resp = research_client.get("/api/deep-research/settings", headers=_auth(user_id))
        assert resp.status_code == 200, resp.text
        assert resp.json()["enabled"] is False
    finally:
        asyncio.run(_restore_dr_meta())


# ── Corte 04B (revisão): histórico durável, escopo e rollback por flag ──────


async def _seed_conversation(user_id: str, title: str = "conv", project_id: str | None = None) -> str:
    conv_id = f"dr-hist-conv-{_suffix()}"
    db = await dbmod.get_db()
    try:
        await db.execute(
            "INSERT INTO conversations (id, user_id, title, project_id) VALUES (?, ?, ?, ?)",
            (conv_id, user_id, title, project_id),
        )
        await db.commit()
    finally:
        await db.close()
    return conv_id


async def _seed_project(user_id: str) -> str:
    proj_id = f"dr-proj-{_suffix()}"
    db = await dbmod.get_db()
    try:
        await db.execute("INSERT INTO projects (id, user_id, name) VALUES (?, ?, 'P')", (proj_id, user_id))
        await db.commit()
    finally:
        await db.close()
    return proj_id


def _history(client: TestClient, user_id: str, conv_id: str):
    return client.get(f"/api/deep-research/conversations/{conv_id}/plans", headers=_auth(user_id))


def test_conversation_history_returns_owner_jobs_newest_first(research_client):
    async def scenario():
        owner = f"dr-hist-{_suffix()}"
        await _seed_user(owner)
        conv_id = await _seed_conversation(owner)
        other_conv = await _seed_conversation(owner, "outra")
        first = _create_draft(research_client, owner, conversation_id=conv_id)
        second = _create_draft(research_client, owner, conversation_id=conv_id)
        _create_draft(research_client, owner, conversation_id=other_conv)
        assert first.status_code == 201 and second.status_code == 201
        return owner, conv_id, first.json()["id"], second.json()["id"]

    owner, conv_id, first_id, second_id = asyncio.run(scenario())
    resp = _history(research_client, owner, conv_id)
    assert resp.status_code == 200, resp.text
    ids = [job["id"] for job in resp.json()]
    assert ids == [second_id, first_id]
    assert all(job["conversation_id"] == conv_id for job in resp.json())


def test_conversation_history_rejects_foreign_conversation(research_client):
    async def scenario():
        owner = f"dr-hist-owner-{_suffix()}"
        outsider = f"dr-hist-outsider-{_suffix()}"
        await _seed_user(owner)
        await _seed_user(outsider)
        conv_id = await _seed_conversation(owner)
        created = _create_draft(research_client, owner, conversation_id=conv_id)
        assert created.status_code == 201, created.text
        return outsider, conv_id

    outsider, conv_id = asyncio.run(scenario())
    resp = _history(research_client, outsider, conv_id)
    assert resp.status_code == 404
    assert resp.json()["detail"] == "deep_research_not_found"
    # Conversa inexistente também é 404 (sem vazar existência).
    assert _history(research_client, outsider, f"dr-hist-missing-{_suffix()}").status_code == 404


@pytest.mark.asyncio
async def test_conversation_history_two_terminal_reports_reopen(research_client, monkeypatch):
    user_id = f"dr-hist-two-{_suffix()}"
    await _seed_user(user_id)
    _install_paris_fakes(monkeypatch)
    conv_id = await _seed_conversation(user_id)

    job_ids = []
    for idx in range(2):
        created = _create_draft(research_client, user_id, conversation_id=conv_id)
        assert created.status_code == 201, created.text
        job_id = created.json()["id"]
        job_ids.append(job_id)
        assert _start(research_client, user_id, job_id, key=f"hist-start-{idx}").status_code == 202
        final = await svc.run_job_by_id(job_id)
        assert final is not None and final["status"] in {"completed", "partial", "failed"}

    resp = _history(research_client, user_id, conv_id)
    assert resp.status_code == 200, resp.text
    jobs = {job["id"]: job for job in resp.json()}
    assert set(jobs) == set(job_ids)
    for job in jobs.values():
        assert job["result"] is not None
        assert job["result"]["report"]


@pytest.mark.asyncio
async def test_flag_off_preserves_get_cancel_and_history_but_blocks_new(research_client, monkeypatch):
    user_id = f"dr-rollback-{_suffix()}"
    await _seed_user(user_id)
    _install_paris_fakes(monkeypatch)
    conv_id = await _seed_conversation(user_id)
    created = _create_draft(research_client, user_id, conversation_id=conv_id)
    assert created.status_code == 201, created.text
    job_id = created.json()["id"]
    assert _start(research_client, user_id, job_id).status_code == 202

    try:
        await _set_meta({"deep_research_enabled": "false"})
        # Consulta e histórico continuam para o dono com a flag desligada.
        fetched = research_client.get(f"/api/deep-research/plans/{job_id}", headers=_auth(user_id))
        assert fetched.status_code == 200, fetched.text
        history = _history(research_client, user_id, conv_id)
        assert history.status_code == 200, history.text
        assert [job["id"] for job in history.json()] == [job_id]
        # Cancelamento preservado.
        cancelled = research_client.post(
            f"/api/deep-research/plans/{job_id}/cancel", headers=_auth(user_id)
        )
        assert cancelled.status_code == 200, cancelled.text
        assert cancelled.json()["status"] == "cancelled"
        # Novas pesquisas bloqueadas.
        assert _create_draft(research_client, user_id, conversation_id=conv_id).status_code == 403
    finally:
        await _restore_dr_meta()


# ── Corte 04B (revisão 2): vínculo conversa↔projeto no histórico ────────────


@pytest.fixture()
def linked_client(monkeypatch):
    """App isolada com deep-research + conversations (rota normal de mover conversa)."""
    monkeypatch.setattr(svc, "AUTO_EXECUTE", False)
    for key in list(__import__("os").environ):
        if key.startswith("DEEP_RESEARCH_"):
            monkeypatch.delenv(key, raising=False)
    from backend.routers.conversations import router as conversations_router

    app = FastAPI()
    app.include_router(deep_research_router)
    app.include_router(conversations_router)
    return TestClient(app)


def _set_conversation_project(client: TestClient, user_id: str, conv_id: str, project_id: str | None):
    return client.patch(
        f"/api/conversations/{conv_id}", json={"project_id": project_id}, headers=_auth(user_id)
    )


async def _completed_job(client: TestClient, user_id: str, conv_id: str, key: str) -> dict:
    created = _create_draft(client, user_id, conversation_id=conv_id)
    assert created.status_code == 201, created.text
    job = created.json()
    assert _start(client, user_id, job["id"], key=key).status_code == 202
    final = await svc.run_job_by_id(job["id"])
    assert final is not None and final["status"] in {"completed", "partial", "failed"}
    return job


@pytest.mark.asyncio
async def test_history_excludes_job_after_conversation_moves_project(linked_client, monkeypatch):
    user_id = f"dr-link-ab-{_suffix()}"
    await _seed_user(user_id)
    _install_paris_fakes(monkeypatch)
    proj_a = await _seed_project(user_id)
    proj_b = await _seed_project(user_id)
    conv_id = await _seed_conversation(user_id, project_id=proj_a)

    job = await _completed_job(linked_client, user_id, conv_id, key="link-ab-start")
    # Criação derivou o projeto A da conversa (sem project_id explícito).
    assert job["project_id"] == proj_a
    assert [j["id"] for j in _history(linked_client, user_id, conv_id).json()] == [job["id"]]

    moved = _set_conversation_project(linked_client, user_id, conv_id, proj_b)
    assert moved.status_code == 200, moved.text

    history = _history(linked_client, user_id, conv_id)
    assert history.status_code == 200, history.text
    assert [j["id"] for j in history.json()] == []

    # Relatório preservado e acesso avulso do dono por ID (04A), mesmo com flag off.
    try:
        await _set_meta({"deep_research_enabled": "false"})
        fetched = linked_client.get(f"/api/deep-research/plans/{job['id']}", headers=_auth(user_id))
        assert fetched.status_code == 200, fetched.text
        body = fetched.json()
        assert body["project_id"] == proj_a
        assert body["result"] is not None and body["result"]["report"]
        assert _history(linked_client, user_id, conv_id).json() == []
    finally:
        await _restore_dr_meta()


@pytest.mark.asyncio
async def test_history_excludes_job_after_conversation_unlinked_from_project(linked_client, monkeypatch):
    user_id = f"dr-link-unlink-{_suffix()}"
    await _seed_user(user_id)
    _install_paris_fakes(monkeypatch)
    proj_a = await _seed_project(user_id)
    conv_id = await _seed_conversation(user_id, project_id=proj_a)

    job = await _completed_job(linked_client, user_id, conv_id, key="link-unlink-start")
    assert job["project_id"] == proj_a
    assert [j["id"] for j in _history(linked_client, user_id, conv_id).json()] == [job["id"]]

    unlinked = _set_conversation_project(linked_client, user_id, conv_id, None)
    assert unlinked.status_code == 200, unlinked.text
    assert _history(linked_client, user_id, conv_id).json() == []

    fetched = linked_client.get(f"/api/deep-research/plans/{job['id']}", headers=_auth(user_id))
    assert fetched.status_code == 200, fetched.text
    assert fetched.json()["result"]["report"]


@pytest.mark.asyncio
async def test_history_keeps_job_when_conversation_stays_in_project(linked_client, monkeypatch):
    user_id = f"dr-link-stay-{_suffix()}"
    await _seed_user(user_id)
    _install_paris_fakes(monkeypatch)
    proj_a = await _seed_project(user_id)
    conv_id = await _seed_conversation(user_id, project_id=proj_a)

    job = await _completed_job(linked_client, user_id, conv_id, key="link-stay-start")

    stayed = _set_conversation_project(linked_client, user_id, conv_id, proj_a)
    assert stayed.status_code == 200, stayed.text
    history = _history(linked_client, user_id, conv_id)
    assert [j["id"] for j in history.json()] == [job["id"]]
    assert history.json()[0]["result"]["report"]


@pytest.mark.asyncio
async def test_projectless_conversation_job_stays_in_history(linked_client, monkeypatch):
    user_id = f"dr-link-none-{_suffix()}"
    await _seed_user(user_id)
    _install_paris_fakes(monkeypatch)
    proj_a = await _seed_project(user_id)
    conv_id = await _seed_conversation(user_id)  # sem projeto

    # Projeto explícito numa conversa sem projeto diverge do derivado (null).
    conflict = _create_draft(linked_client, user_id, conversation_id=conv_id, project_id=proj_a)
    assert conflict.status_code == 409
    assert conflict.json()["detail"] == "project_mismatch"

    job = await _completed_job(linked_client, user_id, conv_id, key="link-none-start")
    assert job["project_id"] is None
    history = _history(linked_client, user_id, conv_id)
    assert [j["id"] for j in history.json()] == [job["id"]]


@pytest.mark.asyncio
async def test_create_and_update_derive_project_and_reject_conflicts(linked_client):
    user_id = f"dr-link-derive-{_suffix()}"
    await _seed_user(user_id)
    proj_a = await _seed_project(user_id)
    proj_b = await _seed_project(user_id)
    conv_a = await _seed_conversation(user_id, "em A", project_id=proj_a)
    conv_b = await _seed_conversation(user_id, "em B", project_id=proj_b)

    conflict = _create_draft(linked_client, user_id, conversation_id=conv_a, project_id=proj_b)
    assert conflict.status_code == 409
    assert conflict.json()["detail"] == "project_mismatch"

    created = _create_draft(linked_client, user_id, conversation_id=conv_a)
    assert created.status_code == 201, created.text
    job = created.json()
    assert job["project_id"] == proj_a

    bad_patch = linked_client.patch(
        f"/api/deep-research/plans/{job['id']}", json={"project_id": proj_b}, headers=_auth(user_id)
    )
    assert bad_patch.status_code == 409
    assert bad_patch.json()["detail"] == "project_mismatch"

    ok_patch = linked_client.patch(
        f"/api/deep-research/plans/{job['id']}",
        json={"project_id": proj_a, "scope": "escopo ajustado"},
        headers=_auth(user_id),
    )
    assert ok_patch.status_code == 200, ok_patch.text
    assert ok_patch.json()["project_id"] == proj_a

    # Edição que religa a outra conversa deriva o projeto dela sem informar project_id.
    relink = linked_client.patch(
        f"/api/deep-research/plans/{job['id']}",
        json={"conversation_id": conv_b},
        headers=_auth(user_id),
    )
    assert relink.status_code == 200, relink.text
    assert relink.json()["conversation_id"] == conv_b
    assert relink.json()["project_id"] == proj_b
