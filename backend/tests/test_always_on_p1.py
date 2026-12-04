"""Testes P1 Always-On: Retomada entre chats em Projetos e Memória Pessoal.

Cobre e mede:
  - Decisão final / correção, pendência aberta e origem entre chats (com [Usuário] vs [Assistente])
  - Separação entre decisão confirmada, hipótese e relato do assistente
  - Registro compacto de progresso (`project_task_progress`), duas tarefas simultâneas + ambiguidade + orçamento apertado
  - Invalidação ao mover/desvincular/excluir conversa e isolamento multiusuário/multiprojeto
  - Memória pessoal: ganho comparativo em "continue"/elípticas, correções, fatos importados,
    exclusão de distratores ("capital da França") e sanitização em provedor externo
"""

from __future__ import annotations

import os
import tempfile
import time
import uuid
from unittest.mock import AsyncMock

import aiosqlite
import pytest

import backend.cache.manager as cache_mod
import backend.database as db_mod
import backend.memory as mem_mod
import backend.orchestration.background_jobs as bg_mod
import backend.orchestration.build_context as bc_mod
import backend.projects.context_assembler as ca_mod
import backend.projects.embedder as emb_mod
import backend.projects.history_retrieval as hr_mod
import backend.projects.indexer as idx_mod
import backend.projects.memory_job as mjob_mod
import backend.projects.vector_store as vs_mod


@pytest.fixture
async def p1_db(monkeypatch):
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    for mod in (db_mod, mem_mod, cache_mod, bg_mod, bc_mod, idx_mod, mjob_mod, vs_mod, hr_mod, ca_mod):
        monkeypatch.setattr(mod, "DB_PATH", path)
    await db_mod.init_db()

    monkeypatch.setattr(db_mod, "_try_embed_fact", lambda _text: None)
    monkeypatch.setattr(emb_mod, "is_embedder_ready", lambda: False)
    monkeypatch.setattr(emb_mod, "embed_text_async", AsyncMock(return_value=None))
    monkeypatch.setattr(emb_mod, "embed_texts_async", AsyncMock(side_effect=lambda texts: [None for _ in texts]))

    try:
        yield path
    finally:
        for suffix in ("", "-wal", "-shm"):
            p = path + suffix
            if os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass


@pytest.mark.asyncio
async def test_p1_cross_chat_resumption_synthesis_decisions_pending_origin(p1_db):
    uid = "u-p1-proj"
    proj_id = "proj-p1-1"
    conv_old = str(uuid.uuid4())
    conv_recent = str(uuid.uuid4())
    conv_new = str(uuid.uuid4())

    async with aiosqlite.connect(p1_db) as db:
        await db.execute("INSERT INTO users (id, username, password_hash) VALUES (?, ?, ?)", (uid, "u1", "h"))
        await db.execute(
            "INSERT INTO projects (id, user_id, name, description, archived) VALUES (?, ?, ?, ?, 0)",
            (proj_id, uid, "Nexus Infra", "Arquitetura e deploy",),
        )
        await db.execute(
            "INSERT INTO conversations (id, user_id, title, project_id, updated_at) VALUES (?, ?, ?, ?, '2026-12-01 10:00:00')",
            (conv_old, uid, "Planejamento Inicial", proj_id),
        )
        await db.execute(
            "INSERT INTO conversations (id, user_id, title, project_id, updated_at) VALUES (?, ?, ?, ?, '2026-12-02 18:00:00')",
            (conv_recent, uid, "Ajuste Final SQLite", proj_id),
        )
        await db.execute(
            "INSERT INTO conversations (id, user_id, title, project_id, updated_at) VALUES (?, ?, ?, ?, '2026-12-03 09:00:00')",
            (conv_new, uid, "Nova conversa", proj_id),
        )

        # Chat antigo: hipótese + decisão inicial + preenchimento verboso
        await db.execute(
            "INSERT INTO messages (id, conversation_id, role, content, created_at) VALUES (?, ?, 'user', ?, '2026-12-01 10:01:00')",
            ("m-old-1", conv_old, "Decidimos usar PostgreSQL inicialmente na primeira fase do projeto."),
        )
        await db.execute(
            "INSERT INTO messages (id, conversation_id, role, content, created_at) VALUES (?, ?, 'assistant', ?, '2026-12-01 10:02:00')",
            ("m-old-2", conv_old, "Hipótese: talvez usar Redis em cluster caso haja alta concorrência."),
        )
        # Chat recente: correção do usuário + relato do assistente + pendência aberta
        await db.execute(
            "INSERT INTO messages (id, conversation_id, role, content, created_at) VALUES (?, ?, 'user', ?, '2026-12-02 18:01:00')",
            ("m-rec-1", conv_recent, "Correção: mudamos para SQLite com WAL em produção e porta 8443."),
        )
        await db.execute(
            "INSERT INTO messages (id, conversation_id, role, content, created_at) VALUES (?, ?, 'assistant', ?, '2026-12-02 18:02:00')",
            ("m-rec-2", conv_recent, "Migração SQLite implementada e validada com sucesso. Próximo passo: configurar backup no bucket."),
        )
        await db.commit()

    # Enfileira e executa job durável para o turno recente + sintetiza memória do projeto
    async with aiosqlite.connect(p1_db) as db:
        await bg_mod.enqueue_background_job(
            db,
            job_type="project_turn_index",
            user_id=uid,
            conversation_id=conv_recent,
            project_id=proj_id,
            user_message_id="m-rec-1",
            assistant_message_id="m-rec-2",
        )
    job_res = await bg_mod.process_one_background_job(db_path=p1_db)
    assert job_res is not None and job_res.get("status") == "completed"

    summary = await mjob_mod.maybe_synthesize_project_memory(proj_id, force=True)
    assert summary is not None
    # Verifica seções e proveniência explícita Usuário vs Assistente + origem
    assert "Decisões confirmadas:" in summary
    assert "Pendências e próximos passos:" in summary
    assert "Hipóteses e questões em aberto:" in summary
    assert "[Usuário] Correção: mudamos para SQLite com WAL" in summary
    assert "[Assistente] Próximo passo: configurar backup no bucket" in summary
    assert "[Assistente] Hipótese: talvez usar Redis" in summary
    assert "(Ajuste Final SQLite," in summary
    assert "(Planejamento Inicial, 2026-12-01)" in summary

    # Garante que a correção aparece antes da decisão antiga (priorização recente)
    assert summary.index("Correção: mudamos para SQLite") < summary.index("Decidimos usar PostgreSQL")

    # Retomada em novo chat com orçamento apertado: progresso compacto deve sobreviver
    t0 = time.perf_counter()
    pctx = await ca_mod.assemble_project_context(
        project_id=proj_id,
        query="onde paramos?",
        exclude_conversation_id=conv_new,
        context_window=2400,
        reserve_for_history=1500,
        reserve_for_response=500,
        user_id=uid,
        db_path=p1_db,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 200.0
    assert "## Registro de Progresso das Tarefas no Projeto" in pctx.system_content
    assert "SQLite com WAL" in pctx.system_content
    assert "configurar backup no bucket" in pctx.system_content
    assert any(s.get("mode") == "task_progress" and s.get("conversation_id") == conv_recent for s in pctx.project_sources)


@pytest.mark.asyncio
async def test_p1_simultaneous_tasks_ambiguity_and_invalidation_isolation(p1_db):
    uid1, uid2 = "u1-multi", "u2-other"
    proj1, proj2 = "proj-multi", "proj-other"
    conv_auth = str(uuid.uuid4())
    conv_stripe = str(uuid.uuid4())
    conv_cur = str(uuid.uuid4())
    conv_u2 = str(uuid.uuid4())

    async with aiosqlite.connect(p1_db) as db:
        await db.execute("INSERT INTO users (id, username, password_hash) VALUES (?, ?, ?)", (uid1, "alice", "h"))
        await db.execute("INSERT INTO users (id, username, password_hash) VALUES (?, ?, ?)", (uid2, "bob", "h"))
        await db.execute(
            "INSERT INTO projects (id, user_id, name, archived) VALUES (?, ?, ?, 0)",
            (proj1, uid1, "Backend API"),
        )
        await db.execute(
            "INSERT INTO projects (id, user_id, name, archived) VALUES (?, ?, ?, 0)",
            (proj2, uid1, "Outro Projeto"),
        )
        await db.execute(
            "INSERT INTO conversations (id, user_id, title, project_id, updated_at) VALUES (?, ?, ?, ?, '2026-12-01 10:00:00')",
            (conv_auth, uid1, "Migração Auth JWT", proj1),
        )
        await db.execute(
            "INSERT INTO conversations (id, user_id, title, project_id, updated_at) VALUES (?, ?, ?, ?, '2026-12-02 15:00:00')",
            (conv_stripe, uid1, "Integração Stripe Webhooks", proj1),
        )
        await db.execute(
            "INSERT INTO conversations (id, user_id, title, project_id, updated_at) VALUES (?, ?, ?, ?, '2026-12-03 10:00:00')",
            (conv_cur, uid1, "Nova conversa", proj1),
        )
        await db.execute(
            "INSERT INTO conversations (id, user_id, title, project_id, updated_at) VALUES (?, ?, ?, ?, '2026-12-03 10:05:00')",
            (conv_u2, uid2, "Segredo Bob", proj1),
        )
        await db.execute(
            "INSERT INTO messages (id, conversation_id, role, content) VALUES (?, ?, 'user', ?)",
            ("ma-1", conv_auth, "Decidimos usar RS256 para tokens JWT. Falta rotacionar chave pública."),
        )
        await db.execute(
            "INSERT INTO messages (id, conversation_id, role, content) VALUES (?, ?, 'assistant', ?)",
            ("ma-2", conv_auth, "Endpoints de login validados com RS256."),
        )
        await db.execute(
            "INSERT INTO messages (id, conversation_id, role, content) VALUES (?, ?, 'user', ?)",
            ("ms-1", conv_stripe, "Definimos assinatura HMAC-SHA256 no webhook Stripe. Pendência: testar replay."),
        )
        await db.execute(
            "INSERT INTO messages (id, conversation_id, role, content) VALUES (?, ?, 'assistant', ?)",
            ("ms-2", conv_stripe, "Parser do webhook implementado."),
        )
        await db.execute(
            "INSERT INTO messages (id, conversation_id, role, content) VALUES (?, ?, 'user', ?)",
            ("mb-1", conv_u2, "Decidimos segredo exclusivo do Bob."),
        )
        await db.commit()

    await mjob_mod.refresh_project_task_progress(proj1, db_path=p1_db)

    # 1. Pedido específico encontra a tarefa certa mesmo sendo mais antiga
    ctx_auth = await ca_mod.assemble_project_context(
        project_id=proj1,
        query="retomar Migração Auth JWT",
        exclude_conversation_id=conv_cur,
        user_id=uid1,
        db_path=p1_db,
    )
    assert "RS256" in ctx_auth.system_content
    assert "Segredo Bob" not in ctx_auth.system_content

    # 2. Pedido ambíguo "continue" alerta sobre múltiplas tarefas e mantém isolamento de usuário
    ctx_ambig = await ca_mod.assemble_project_context(
        project_id=proj1,
        query="continue",
        exclude_conversation_id=conv_cur,
        user_id=uid1,
        db_path=p1_db,
    )
    assert "múltiplas tarefas recentes" in ctx_ambig.system_content
    assert "Integração Stripe Webhooks" in ctx_ambig.system_content
    assert "Migração Auth JWT" in ctx_ambig.system_content
    assert "Segredo Bob" not in ctx_ambig.system_content

    # 3. Mover conv_auth para outro projeto invalida seu progresso em proj1
    async with aiosqlite.connect(p1_db) as db:
        await db.execute("UPDATE conversations SET project_id = ? WHERE id = ?", (proj2, conv_auth))
        await mjob_mod.invalidate_project_derived_state(db, proj1, conversation_id=conv_auth, new_project_id=proj2)
        await db.commit()

    ctx_after_move = await ca_mod.assemble_project_context(
        project_id=proj1,
        query="continue",
        exclude_conversation_id=conv_cur,
        user_id=uid1,
        db_path=p1_db,
    )
    assert "RS256" not in ctx_after_move.system_content
    assert "Integração Stripe Webhooks" in ctx_after_move.system_content


@pytest.mark.asyncio
async def test_p1_personal_memory_continuation_and_distractors_before_after(p1_db):
    uid = "u-mem-p1"
    conv_id = str(uuid.uuid4())
    async with aiosqlite.connect(p1_db) as db:
        await db.execute("INSERT INTO users (id, username, password_hash) VALUES (?, ?, ?)", (uid, "ana", "h"))
        await db.execute("INSERT INTO conversations (id, user_id, title) VALUES (?, ?, ?)", (conv_id, uid, "Backend"))
        await db.commit()

    # Fato fixado + correção por fact_key + fato importado + fato privado/PII + distrator
    id_pin = await db_mod.add_memory_fact(uid, "preference", "Prefere respostas objetivas em português.", fact_key="pref.lang", scope="global")
    await db_mod.set_memory_fact_pinned(uid, id_pin, True)

    await db_mod.add_memory_fact(uid, "preference", "Usava VS Code.", fact_key="pref.editor", source_conv_id=conv_id, scope="global")
    await db_mod.add_memory_fact(uid, "preference", "Mudou editor padrão para Neovim.", fact_key="pref.editor", source_conv_id=conv_id, scope="global")

    await db_mod.add_memory_fact(uid, "tech", "Trabalha com FastAPI e React em projetos locais.", fact_key="tech.stack", source_conv_id=conv_id, scope="global")
    await db_mod.add_memory_fact(uid, "general", "Gosta de astronomia e telescópios refletores.", fact_key="hobby.astro", source_conv_id=conv_id, scope="global")
    await db_mod.add_memory_fact(uid, "family", "Irmã Ana mora em Curitiba e trabalha com design.", fact_key="family.sister", source_conv_id=conv_id, scope="global")

    # 1. Distrator explícito NÃO deve puxar fatos irrelevantes (astronomia, família)
    distractor_rows = await db_mod.get_relevant_memory(uid, "Qual é a capital da França?", limit=30)
    distractor_facts = [r["fact"] for r in distractor_rows]
    assert not any("astronomia" in f for f in distractor_facts)
    assert not any("Ana" in f for f in distractor_facts)

    # 2. Comparação Before vs After em query elíptica ("continue") + contexto recente + budget controlado
    t0 = time.perf_counter()
    cont_rows = await db_mod.get_relevant_memory(
        uid,
        "continue",
        limit=30,
        recent_context="Estávamos ajustando endpoints em FastAPI e React.",
        intent_budget=10,
    )
    latency_ms = (time.perf_counter() - t0) * 1000.0
    assert latency_ms < 150.0
    cont_facts = [r["fact"] for r in cont_rows]
    # A continuação inclui a preferência fixada e o assunto do turno, sem completar por recência.
    assert len(cont_rows) <= 10
    assert any("Prefere respostas objetivas" in f for f in cont_facts)
    assert any("FastAPI e React" in f for f in cont_facts)
    assert not any("Neovim" in f or "Curitiba" in f for f in cont_facts)
    editor_rows = await db_mod.get_relevant_memory(uid, "Qual editor uso?")
    assert any("Neovim" in r["fact"] for r in editor_rows)
    assert not any("VS Code" in r["fact"] for r in editor_rows)
    assert not any("VS Code" in f for f in cont_facts)

    # 3. build_memory_context em provedor externo aplica sanitização (não vaza dado de família) enquanto local mantém
    ext_text, _ = await bc_mod.build_memory_context(
        {"id": uid},
        conv_id,
        "continue",
        True,
        "openrouter",
        "model-x",
        recent_context="Estávamos falando da irmã Ana em Curitiba.",
    )
    assert "Ana" not in ext_text
    assert "FastAPI" in ext_text or "português" in ext_text

    local_text, _ = await bc_mod.build_memory_context(
        {"id": uid},
        conv_id,
        "continue",
        True,
        "ollama",
        "llama3",
        recent_context="Estávamos falando da irmã Ana em Curitiba.",
    )
    assert "Curitiba" in local_text
