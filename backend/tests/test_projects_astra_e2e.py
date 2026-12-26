"""
Testes end-to-end e de regressão para o Plano de Projetos (melhorias/plano-projetos-astra.md).

Cobre:
  1. Reprodução pelo chat real (_process_turn com FakeProvider) listando 6 perguntas + sem resposta + janela curta + paginação/continuação
  2. Isolamento multi-usuário/multi-projeto, movimentação, desvinculação e exclusão imediata
  3. Consulta temática com decisão corrigida e fallback lexical sem vetores
  4. Estados de projeto vazio, índice incompleto ("busca parcial") e poda por orçamento consistente com project_sources
  5. Estados do anexo, listagem leve, original ausente com texto recuperado e promoção de anexo
  6. Extração estruturada: tabela DOCX, CSV > 100 linhas e PDF misto (nativo + escaneado/lacuna)
  7. Duplicata vs revisão de mesmo tamanho, preservação em falha e retomada de jobs pós-reinício
  8. Reparo idempotente, síntese sem misturar conversas intercaladas e diagnóstico do projeto
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import aiosqlite
import docx
import pypdf
import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend import database as dbmod
import backend.projects.vector_store as vs
import backend.projects.indexer as idx
import backend.projects.memory_job as mj
import backend.projects.context_builder as cb
import backend.projects.context_assembler as ca
import backend.projects.history_retrieval as hr
import backend.projects.embedder as emb
from backend.attachments.extractors import extract_structured
from backend.routers import projects as proj_router
from backend.routers import conversations as conv_router
from backend.routers import chat as chat_router


@pytest.fixture
async def iso_db(tmp_path, monkeypatch):
    db_file = tmp_path / "astra_projects.db"
    storage_dir = tmp_path / "project_files"
    storage_dir.mkdir(parents=True, exist_ok=True)
    att_dir = tmp_path / "attachments"
    att_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(dbmod, "DB_PATH", db_file)
    for mod in (vs, idx, mj, cb, ca, hr):
        monkeypatch.setattr(mod, "DB_PATH", db_file)
    monkeypatch.setattr(proj_router, "STORAGE_ROOT", storage_dir)

    await dbmod.init_db()
    return db_file, storage_dir, att_dir


class _FakeWS:
    def __init__(self):
        self.frames: list[dict] = []

    async def send_json(self, payload: dict):
        self.frames.append(payload)


def _auth_override(user_id: str, username: str = "tester"):
    return {"id": user_id, "username": username, "role": "user"}


async def _seed_user_and_model(db, user_id: str, username: str = "u"):
    await db.execute(
        "INSERT OR IGNORE INTO users (id, username, password_hash) VALUES (?, ?, ?)",
        (user_id, username, "hash"),
    )
    await db.execute(
        "INSERT OR IGNORE INTO providers (id, name, base_url, is_free, enabled) VALUES ('mock', 'MockProv', 'http://localhost', 1, 1)"
    )
    await db.execute(
        "INSERT OR IGNORE INTO models (id, provider_id, name, display_name, context_length, enabled) VALUES ('mock/model', 'mock', 'model', 'Mock Model', 8192, 1)"
    )


@pytest.mark.asyncio
async def test_real_chat_turn_lists_six_questions_without_vectors_and_with_unanswered_and_competing_files(iso_db, monkeypatch):
    """
    Reprodução pelo chat real com provedor simulado e serviço de vetores desligado:
    - Duas conversas com 6 perguntas conhecidas (incluindo uma sem resposta e um comando)
    - Arquivos grandes disputando orçamento de tokens
    - Terceira conversa vazia pergunta "Quais perguntas eu já fiz nas outras conversas deste projeto?"
    - Valida que todas as 6 perguntas e suas origens chegam ao provedor e ficam em project_sources.
    """
    db_file, _storage_dir, _att_dir = iso_db
    uid = str(uuid.uuid4())
    pid = str(uuid.uuid4())
    c1 = str(uuid.uuid4())
    c2 = str(uuid.uuid4())
    c3 = str(uuid.uuid4())

    questions_c1 = [
        (str(uuid.uuid4()), "Qual o prazo de entrega do módulo Alpha?", "2026-10-01T10:00:00"),
        (str(uuid.uuid4()), "Qual banco de dados vamos usar no serviço Beta?", "2026-10-01T10:05:00"),
        (str(uuid.uuid4()), "/resumir arquitetura de filas", "2026-10-01T10:10:00"),
    ]
    questions_c2 = [
        (str(uuid.uuid4()), "Quem aprova o orçamento de infraestrutura?", "2026-10-02T09:00:00"),
        (str(uuid.uuid4()), "Qual a política de retenção de logs?", "2026-10-02T09:05:00"),
        (str(uuid.uuid4()), "Essa pergunta ficou sem resposta do assistente?", "2026-10-02T09:10:00"),
    ]

    async with aiosqlite.connect(db_file) as db:
        await _seed_user_and_model(db, uid, "alice")
        await db.execute(
            "INSERT INTO projects (id, user_id, name, description, instructions) VALUES (?, ?, ?, ?, ?)",
            (pid, uid, "Projeto Astra", "Sistema corporativo", "Cite sempre a origem."),
        )
        await db.execute(
            "INSERT INTO conversations (id, user_id, title, project_id, updated_at) VALUES (?, ?, ?, ?, '2026-10-01T10:10:00')",
            (c1, uid, "Arquitetura Base", pid),
        )
        await db.execute(
            "INSERT INTO conversations (id, user_id, title, project_id, updated_at) VALUES (?, ?, ?, ?, '2026-10-02T09:10:00')",
            (c2, uid, "Governança e Custos", pid),
        )
        await db.execute(
            "INSERT INTO conversations (id, user_id, title, project_id, updated_at) VALUES (?, ?, ?, ?, '2026-10-03T08:00:00')",
            (c3, uid, "Auditoria Atual", pid),
        )
        for mid, qtxt, ts in questions_c1:
            await db.execute(
                "INSERT INTO messages (id, conversation_id, role, content, created_at) VALUES (?, ?, 'user', ?, ?)",
                (mid, c1, qtxt, ts),
            )
            await db.execute(
                "INSERT INTO messages (id, conversation_id, role, content, created_at) VALUES (?, ?, 'assistant', ?, ?)",
                (str(uuid.uuid4()), c1, f"Resposta para: {qtxt}", ts[:-1] + "5"),
            )
        for idx_q, (mid, qtxt, ts) in enumerate(questions_c2):
            await db.execute(
                "INSERT INTO messages (id, conversation_id, role, content, created_at) VALUES (?, ?, 'user', ?, ?)",
                (mid, c2, qtxt, ts),
            )
            # Última pergunta fica propositalmente SEM resposta
            if idx_q < 2:
                await db.execute(
                    "INSERT INTO messages (id, conversation_id, role, content, created_at) VALUES (?, ?, 'assistant', ?, ?)",
                    (str(uuid.uuid4()), c2, f"Resposta para: {qtxt}", ts[:-1] + "5"),
                )

        # Arquivo grande disputando espaço com o histórico
        huge_doc = ("Especificação extensa de infraestrutura e compliance. " * 400).strip()
        await db.execute(
            """INSERT INTO project_files
               (id, project_id, filename, mime_type, extracted_text, size_bytes, file_size, token_count, index_status)
               VALUES (?, ?, 'manual_grande.txt', 'text/plain', ?, ?, ?, ?, 'ready')""",
            (str(uuid.uuid4()), pid, huge_doc, len(huge_doc), len(huge_doc), len(huge_doc) // 4),
        )
        await db.commit()

    # Desliga serviço de vetores
    monkeypatch.setattr(emb, "is_embedder_ready", lambda: False)
    monkeypatch.setattr(emb, "embed_text_async", AsyncMock(return_value=None))
    monkeypatch.setattr(emb, "embed_texts_async", AsyncMock(return_value=[]))
    monkeypatch.setattr(vs, "is_embedder_ready", lambda: False)
    monkeypatch.setattr(vs, "embed_text_async", AsyncMock(return_value=None))

    captured_payloads: list[list[dict]] = []

    async def fake_resolve_and_stream(
        ws, db, conversation_id, user_id, model_id, provider_id,
        history, context_fingerprint, bypass_cache, **kwargs
    ):
        captured_payloads.append(history)
        return ("Aqui estão as 6 perguntas feitas nas outras conversas.", None, model_id, provider_id, {})

    monkeypatch.setattr(chat_router, "resolve_and_stream", fake_resolve_and_stream)
    monkeypatch.setattr(chat_router, "extract_user_memory_background", AsyncMock(return_value=None))

    ws = _FakeWS()
    async with aiosqlite.connect(db_file) as db:
        req = {
            "request_id": str(uuid.uuid4()),
            "conversation_id": c3,
            "message": "Quais perguntas eu já fiz nas outras conversas deste projeto?",
            "model_id": "mock/model",
            "provider_id": "mock",
            "project_id": pid,
            "use_memory": False,
            "web_search": False,
            "fusion": False,
            "project_context_debug": True,
        }
        await chat_router._process_turn(
            ws, db, req, _auth_override(uid, "alice"),
            c3, req["message"], "mock/model", "mock",
            False, [], pid, True, False, False, False,
        )

    assert len(captured_payloads) == 1
    sys_msg = captured_payloads[0][0]["content"]
    for mid, qtxt, _ts in questions_c1 + questions_c2:
        assert qtxt in sys_msg, f"Faltou pergunta no prompt entregue ao provedor: {qtxt}"
        assert mid in sys_msg
    assert "sem resposta" in sys_msg
    assert "pedido/comando" in sys_msg
    assert "Mostrando 6 de 6" in sys_msg

    stream_ends = [f for f in ws.frames if f.get("type") == "stream_end"]
    assert len(stream_ends) == 1
    sources = stream_ends[0].get("project_sources") or []
    chat_sources = [s for s in sources if s["kind"] == "chat"]
    assert len(chat_sources) == 6
    assert {s["message_id"] for s in chat_sources} == {m[0] for m in (questions_c1 + questions_c2)}
    assert {s["conversation_id"] for s in chat_sources} == {c1, c2}

    # Valida persistência via endpoint GET /api/conversations/{c3}
    from backend.main import app
    from backend.auth import get_current_user
    app.dependency_overrides[get_current_user] = lambda: _auth_override(uid, "alice")
    try:
        with TestClient(app) as client:
            resp = client.get(f"/api/conversations/{c3}")
            assert resp.status_code == 200
            msgs = resp.json()["messages"]
            asst = [m for m in msgs if m["role"] == "assistant"][-1]
            assert len([s for s in (asst.get("project_sources") or []) if s["kind"] == "chat"]) == 6
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_listing_pagination_and_continuation_without_duplicates(iso_db):
    """Histórico grande: pagina com 'Mostrando X de Y' e continua sem duplicar itens."""
    db_file, _storage_dir, _att_dir = iso_db
    uid = str(uuid.uuid4())
    pid = str(uuid.uuid4())
    c1 = str(uuid.uuid4())
    c_cur = str(uuid.uuid4())

    async with aiosqlite.connect(db_file) as db:
        await _seed_user_and_model(db, uid, "bob")
        await db.execute("INSERT INTO projects (id, user_id, name) VALUES (?, ?, 'P')", (pid, uid))
        await db.execute("INSERT INTO conversations (id, user_id, title, project_id) VALUES (?, ?, 'Longa', ?)", (c1, uid, pid))
        await db.execute("INSERT INTO conversations (id, user_id, title, project_id) VALUES (?, ?, 'Atual', ?)", (c_cur, uid, pid))
        for i in range(1, 26):
            await db.execute(
                "INSERT INTO messages (id, conversation_id, role, content, created_at) VALUES (?, ?, 'user', ?, ?)",
                (f"m-{i:02d}", c1, f"Pergunta detalhada número {i:02d} sobre módulo {i:02d}?", f"2026-10-01T10:{i:02d}:00"),
            )
        await db.commit()

    p1 = await ca.assemble_project_context(
        project_id=pid,
        query="Quais perguntas eu já fiz nas outras conversas deste projeto?",
        exclude_conversation_id=c_cur,
        user_id=uid,
        safe_input_tokens=8000,
        db_path=str(db_file),
    )
    assert "Mostrando 20 de 25" in p1.system_content
    ids_p1 = [s["message_id"] for s in p1.project_sources if s["kind"] == "chat"]
    assert len(ids_p1) == 20

    # Simula resposta anterior informando paginação e usuário pedindo continuação
    p2 = await ca.assemble_project_context(
        project_id=pid,
        query="Continue mostrando as próximas perguntas",
        exclude_conversation_id=c_cur,
        user_id=uid,
        conversation_history=[
            {"role": "assistant", "content": "Mostrando 20 de 25 (itens 1–20 de 25). Deseja continuar?"}
        ],
        safe_input_tokens=8000,
        db_path=str(db_file),
    )
    ids_p2 = [s["message_id"] for s in p2.project_sources if s["kind"] == "chat"]
    assert len(ids_p2) == 5
    assert set(ids_p1).isdisjoint(set(ids_p2)), "Continuação não pode repetir itens já mostrados"
    assert "Mostrando 5 de 25" in p2.system_content


@pytest.mark.asyncio
async def test_multi_project_multi_user_isolation_and_move_detach_delete(iso_db):
    """
    Cenário:
    - 3 chats no projeto A, 1 no projeto B com assunto idêntico, segundo usuário com projeto de mesmo nome.
    - Mover, desvincular e excluir um chat muda imediatamente o escopo e invalida derivados preservando notas manuais.
    """
    db_file, _storage_dir, _att_dir = iso_db
    u1 = str(uuid.uuid4())
    u2 = str(uuid.uuid4())
    pa = str(uuid.uuid4())
    pb = str(uuid.uuid4())
    pu2 = str(uuid.uuid4())
    c_a1, c_a2, c_a3 = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    c_b1, c_u2 = str(uuid.uuid4()), str(uuid.uuid4())

    async with aiosqlite.connect(db_file) as db:
        await _seed_user_and_model(db, u1, "user1")
        await _seed_user_and_model(db, u2, "user2")
        await db.execute("INSERT INTO projects (id, user_id, name) VALUES (?, ?, 'Orçamento')", (pa, u1))
        await db.execute("INSERT INTO projects (id, user_id, name) VALUES (?, ?, 'Projeto B')", (pb, u1))
        await db.execute("INSERT INTO projects (id, user_id, name) VALUES (?, ?, 'Orçamento')", (pu2, u2))
        await db.execute(
            """INSERT INTO project_memory (id, project_id, summary_text, manual_notes, auto_summary_text)
               VALUES (?, ?, ?, 'Nota manual importante.', 'Resumo automático do projeto:\n• Decisão antiga')""",
            (str(uuid.uuid4()), pa, "Nota manual importante.\n\n---\nResumo automático do projeto:\n• Decisão antiga"),
        )

        for cid, owner, proj, title, body in [
            (c_a1, u1, pa, "Chat A1", "Decidimos usar PostgreSQL no projeto A1"),
            (c_a2, u1, pa, "Chat A2", "Revisar orçamento de nuvem no A2"),
            (c_a3, u1, pa, "Chat A3", "Consulta atual no projeto A"),
            (c_b1, u1, pb, "Chat B1", "Decidimos usar PostgreSQL no projeto B1 secreto"),
            (c_u2, u2, pu2, "Chat U2", "Decidimos usar PostgreSQL no usuário 2"),
        ]:
            await db.execute(
                "INSERT INTO conversations (id, user_id, title, project_id) VALUES (?, ?, ?, ?)",
                (cid, owner, title, proj),
            )
            await db.execute(
                "INSERT INTO messages (id, conversation_id, role, content, created_at) VALUES (?, ?, 'user', ?, '2026-10-05T10:00:00')",
                (f"m-{cid}", cid, body),
            )
            # Pre-seed stale/active chat_chunk
            await db.execute(
                """INSERT INTO chat_chunks (id, chat_session_id, project_id, chunk_text, user_message_id)
                   VALUES (?, ?, ?, ?, ?)""",
                (str(uuid.uuid4()), cid, proj, body, f"m-{cid}"),
            )
        await db.commit()

    # 1. Consulta no projeto A vê apenas A1 e A2 (nunca B1 ou U2)
    ctx_a = await ca.assemble_project_context(
        project_id=pa,
        query="O que decidimos sobre PostgreSQL?",
        exclude_conversation_id=c_a3,
        user_id=u1,
        db_path=str(db_file),
    )
    assert "Chat A1" in ctx_a.system_content
    assert "projeto B1 secreto" not in ctx_a.system_content
    assert "usuário 2" not in ctx_a.system_content

    # 2. Move Chat A1 -> Projeto B via API
    from backend.main import app
    from backend.auth import get_current_user
    app.dependency_overrides[get_current_user] = lambda: _auth_override(u1, "user1")
    try:
        with TestClient(app) as client:
            res_move = client.patch(f"/api/conversations/{c_a1}", json={"project_id": pb})
            assert res_move.status_code == 200

            # Imediatamente após mover, Projeto A não enxerga mais Chat A1 e nota manual sobreviveu
            ctx_a_after_move = await ca.assemble_project_context(
                project_id=pa,
                query="O que decidimos sobre PostgreSQL?",
                exclude_conversation_id=c_a3,
                user_id=u1,
                db_path=str(db_file),
            )
            assert "Chat A1" not in ctx_a_after_move.system_content
            assert "Nota manual importante." in ctx_a_after_move.system_content
            assert "Decisão antiga" not in ctx_a_after_move.system_content

            # Projeto B agora enxerga Chat A1
            ctx_b_after_move = await ca.assemble_project_context(
                project_id=pb,
                query="O que decidimos sobre PostgreSQL?",
                exclude_conversation_id=c_b1,
                user_id=u1,
                db_path=str(db_file),
            )
            assert "Chat A1" in ctx_b_after_move.system_content

            # Desvincula Chat A2 (project_id = None) e exclui Chat A1
            assert client.patch(f"/api/conversations/{c_a2}", json={"project_id": None}).status_code == 200
            assert client.delete(f"/api/conversations/{c_a1}").status_code == 200

            ctx_b_after_del = await ca.assemble_project_context(
                project_id=pb,
                query="O que decidimos sobre PostgreSQL?",
                exclude_conversation_id=c_b1,
                user_id=u1,
                db_path=str(db_file),
            )
            assert "Chat A1" not in ctx_b_after_del.system_content
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_thematic_correction_and_empty_partial_budget_states(iso_db, monkeypatch):
    """
    - Consulta temática com decisão corrigida depois em outro chat expõe ambas em ordem cronológica com autores/datas.
    - Projeto vazio vs índice incompleto ("busca parcial") vs janela curta removendo fonte da lista final.
    """
    db_file, _storage_dir, _att_dir = iso_db
    uid = str(uuid.uuid4())
    p_empty = str(uuid.uuid4())
    p_corr = str(uuid.uuid4())
    c_curr = str(uuid.uuid4())
    c_old = str(uuid.uuid4())
    c_new = str(uuid.uuid4())

    async with aiosqlite.connect(db_file) as db:
        await _seed_user_and_model(db, uid, "clara")
        await db.execute("INSERT INTO projects (id, user_id, name) VALUES (?, ?, 'Vazio')", (p_empty, uid))
        await db.execute("INSERT INTO projects (id, user_id, name) VALUES (?, ?, 'Decisões')", (p_corr, uid))
        await db.execute("INSERT INTO conversations (id, user_id, title, project_id) VALUES (?, ?, 'Chat Vazio', ?)", (str(uuid.uuid4()), uid, p_empty))
        await db.execute("INSERT INTO conversations (id, user_id, title, project_id) VALUES (?, ?, 'Janela Atual', ?)", (c_curr, uid, p_corr))
        await db.execute("INSERT INTO conversations (id, user_id, title, project_id) VALUES (?, ?, 'Decisão Inicial', ?)", (c_old, uid, p_corr))
        await db.execute("INSERT INTO conversations (id, user_id, title, project_id) VALUES (?, ?, 'Correção Posterior', ?)", (c_new, uid, p_corr))

        await db.execute(
            "INSERT INTO messages (id, conversation_id, role, content, created_at) VALUES ('m-old-u', ?, 'user', 'Qual provedor de cache vamos usar?', '2026-10-01T10:00:00')",
            (c_old,),
        )
        await db.execute(
            "INSERT INTO messages (id, conversation_id, role, content, created_at) VALUES ('m-old-a', ?, 'assistant', 'Decidimos usar Memcached inicialmente para o cache.', '2026-10-01T10:01:00')",
            (c_old,),
        )
        await db.execute(
            "INSERT INTO messages (id, conversation_id, role, content, created_at) VALUES ('m-new-u', ?, 'user', 'Sobre o cache: vamos corrigir a decisão?', '2026-10-05T14:00:00')",
            (c_new,),
        )
        await db.execute(
            "INSERT INTO messages (id, conversation_id, role, content, created_at) VALUES ('m-new-a', ?, 'assistant', 'Correção confirmada: trocamos Memcached por Redis no cache.', '2026-10-05T14:01:00')",
            (c_new,),
        )
        await db.commit()

    monkeypatch.setattr(emb, "is_embedder_ready", lambda: False)
    monkeypatch.setattr(emb, "embed_text_async", AsyncMock(return_value=None))
    monkeypatch.setattr(vs, "is_embedder_ready", lambda: False)
    monkeypatch.setattr(vs, "embed_text_async", AsyncMock(return_value=None))

    # 1. Projeto vazio (só tem o chat atual)
    ctx_empty = await ca.assemble_project_context(
        project_id=p_empty,
        query="O que decidimos nas outras conversas?",
        exclude_conversation_id=None,
        user_id=uid,
        db_path=str(db_file),
    )
    # Sem chat excluído há 1 conversa sem mensagens; com exclusão há 0
    ctx_empty2 = await ca.assemble_project_context(
        project_id=p_empty,
        query="O que decidimos nas outras conversas?",
        exclude_conversation_id="any-other",
        user_id=uid,
        db_path=str(db_file),
    )
    assert "busca parcial" in ctx_empty2.system_content.lower() or "nenhuma correspondência" in ctx_empty2.system_content.lower() or "não há outras conversas" in ctx_empty2.system_content.lower()

    # 2. Projeto com correção e índice vetorial ausente -> busca parcial + ambas conversas em ordem cronológica
    ctx_corr = await ca.assemble_project_context(
        project_id=p_corr,
        query="O que decidimos nas outras conversas sobre cache?",
        exclude_conversation_id=c_curr,
        user_id=uid,
        safe_input_tokens=8000,
        db_path=str(db_file),
    )
    assert "busca parcial" in ctx_corr.system_content.lower()
    pos_old = ctx_corr.system_content.find("Memcached")
    pos_new = ctx_corr.system_content.find("Redis")
    assert 0 < pos_old < pos_new
    assert "Decisão Inicial" in ctx_corr.system_content
    assert "Correção Posterior" in ctx_corr.system_content

    # 3. Janela curta: quando related_chats cai na poda final, project_sources NÃO pode listá-lo
    ctx_short = await ca.assemble_project_context(
        project_id=p_corr,
        query="cache",  # consulta geral (não explícita de histórico), então related_chats é podado primeiro
        exclude_conversation_id=c_curr,
        user_id=uid,
        safe_input_tokens=1024,
        reserve_for_history=800,
        reserve_for_response=500,
        db_path=str(db_file),
    )
    if "related_chats" in ctx_short.trimmed:
        assert not [s for s in ctx_short.project_sources if s["kind"] == "chat"]


@pytest.mark.asyncio
async def test_structured_extractors_docx_table_csv_over_100_and_mixed_pdf(tmp_path, monkeypatch):
    """
    P1 Aceite:
    - Recupera preço presente apenas em tabela DOCX
    - Recupera valor após a linha de dados 100 do CSV
    - Em PDF misto (página 1 texto nativo, página 2 imagem), usa Vision Relay por página ou registra lacuna
    """
    # 1. DOCX com tabela
    docx_path = tmp_path / "proposta.docx"
    d = docx.Document()
    d.add_heading("Valores Comerciais", level=1)
    d.add_paragraph("Segue a tabela atualizada.")
    tbl = d.add_table(rows=2, cols=2)
    tbl.cell(0, 0).text = "Item"
    tbl.cell(0, 1).text = "Preço"
    tbl.cell(1, 0).text = "Licença Enterprise"
    tbl.cell(1, 1).text = "R$ 4.850,00"
    d.save(str(docx_path))

    res_docx = await extract_structured(str(docx_path), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
    assert "R$ 4.850,00" in res_docx.text
    assert any(u.unit_type == "docx_table" and "R$ 4.850,00" in u.content for u in res_docx.units)
    assert res_docx.coverage["table_count"] == 1

    # 2. CSV com 130 linhas
    csv_path = tmp_path / "precos.csv"
    rows = ["codigo,valor"] + [f"ITEM-{i:03d},{i * 10}" for i in range(1, 131)]
    csv_path.write_text("\n".join(rows), encoding="utf-8")

    res_csv = await extract_structured(str(csv_path), "text/csv")
    assert "ITEM-125" in res_csv.text
    assert "1250" in res_csv.text
    assert "Prévia limitada às primeiras 100 de 130 linhas" in res_csv.preview_text
    assert len(res_csv.units) >= 4
    assert all("codigo" in u.content for u in res_csv.units)

    # 3. PDF misto: página 1 com texto nativo, página 2 em branco/escaneada sem texto
    pdf_path = tmp_path / "misto.pdf"
    sample_pdf = ROOT / "melhorias" / "amostras-e-testes" / "vistoria.pdf"
    writer = pypdf.PdfWriter()
    if sample_pdf.exists():
        reader = pypdf.PdfReader(str(sample_pdf))
        writer.add_page(reader.pages[0])
    else:
        # Constrói PDF mínimo válido com texto na página 1
        p1_bytes = (
            b"%PDF-1.4\n"
            b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
            b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n"
            b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >> endobj\n"
            b"4 0 obj << /Length 55 >> stream\nBT /F1 12 Tf 72 720 Td (Pagina um nativa com texto.) Tj ET\nendstream endobj\n"
            b"5 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n"
            b"xref\n0 6\n0000000000 65535 f \n0000000009 00000 n \n0000000058 00000 n \n0000000115 00000 n \n0000000241 00000 n \n0000000346 00000 n \n"
            b"trailer << /Size 6 /Root 1 0 R >>\nstartxref\n414\n%%EOF\n"
        )
        reader = pypdf.PdfReader(io.BytesIO(p1_bytes))
        writer.add_page(reader.pages[0])
    writer.add_blank_page(width=612, height=792)
    with open(pdf_path, "wb") as f:
        writer.write(f)

    import backend.attachments.extractors as ext_mod
    # 3a. Vision Relay desativado -> registra página 2 em omitted_pages e status='partial'
    monkeypatch.setattr(ext_mod, "_vision_relay_enabled", AsyncMock(return_value=False))
    res_pdf_partial = await extract_structured(str(pdf_path), "application/pdf", file_hash="h_misto")
    assert res_pdf_partial.coverage["status"] == "partial"
    assert res_pdf_partial.coverage["omitted_pages"] == [2]
    assert len(res_pdf_partial.coverage["read_pages"]) == 1

    # 3b. Vision Relay ativado -> transcreve página 2
    monkeypatch.setattr(ext_mod, "_vision_relay_enabled", AsyncMock(return_value=True))
    monkeypatch.setattr(ext_mod, "_render_pdf_page", lambda *_a, **_kw: b"\x89PNG\r\n\x1a\n")
    monkeypatch.setattr(ext_mod, "_cached_pdf_text", AsyncMock(return_value=None))
    monkeypatch.setattr(ext_mod, "_save_pdf_text_cache", AsyncMock(return_value=None))
    monkeypatch.setattr(
        ext_mod,
        "_describe_page_image",
        AsyncMock(return_value={"description": "Valor escaneado na página 2: R$ 9.990,00", "relay_model": "vision-mock"}),
    )
    res_pdf_full = await extract_structured(str(pdf_path), "application/pdf", file_hash="h_misto")
    assert res_pdf_full.coverage["status"] == "complete"
    assert res_pdf_full.coverage["ocr_pages"] == [2]
    assert "R$ 9.990,00" in res_pdf_full.text


@pytest.mark.asyncio
async def test_file_states_lightweight_list_duplicate_revision_same_size_and_recovery(iso_db, monkeypatch):
    """
    - Listagem não trafega extracted_text por padrão (?include_text=true preserva compat).
    - Original ausente no disco serve texto recuperado rotulado.
    - Mesmo hash = 409; mesmo nome e mesmo tamanho com hash diferente = nova revisão v2 atômica!
    - Retomada de jobs pendentes após reinício sem duplicação.
    - Promoção de anexo de chat para o projeto.
    """
    db_file, storage_dir, att_dir = iso_db
    uid = str(uuid.uuid4())
    pid = str(uuid.uuid4())

    async with aiosqlite.connect(db_file) as db:
        await _seed_user_and_model(db, uid, "dan")
        await db.execute("INSERT INTO projects (id, user_id, name) VALUES (?, ?, 'Revisões')", (pid, uid))
        await db.commit()

    from backend.routers import projects as proj_router
    monkeypatch.setattr(proj_router, "schedule_file_index", lambda *_a, **_kw: None)
    monkeypatch.setattr(emb, "is_embedder_ready", lambda: False)
    monkeypatch.setattr(emb, "embed_texts_async", AsyncMock(return_value=[[None][0]] * 1))
    monkeypatch.setattr(idx, "embed_texts_async", AsyncMock(side_effect=lambda texts: [None] * len(texts)))

    from backend.main import app
    from backend.auth import get_current_user
    app.dependency_overrides[get_current_user] = lambda: _auth_override(uid, "dan")
    app.dependency_overrides[proj_router._resolve_project_file_user] = lambda: _auth_override(uid, "dan")
    try:
        with TestClient(app) as client:
            v1_bytes = b"Preco do produto Alpha: 150 reais."
            res1 = client.post(
                f"/api/projects/{pid}/files",
                files={"file": ("tabela.txt", io.BytesIO(v1_bytes), "text/plain")},
            )
            assert res1.status_code == 200
            fid = res1.json()["id"]
            await idx.index_project_file(fid)

            # 1. Mesmo hash -> 409 duplicado
            res_dup = client.post(
                f"/api/projects/{pid}/files",
                files={"file": ("copia.txt", io.BytesIO(v1_bytes), "text/plain")},
            )
            assert res_dup.status_code == 409

            # 2. Mesmo nome e MESMO TAMANHO, mas conteúdo alterado ("150" -> "180") -> cria revisão v2!
            v2_bytes = b"Preco do produto Alpha: 180 reais."
            assert len(v1_bytes) == len(v2_bytes)
            res_rev = client.post(
                f"/api/projects/{pid}/files",
                files={"file": ("tabela.txt", io.BytesIO(v2_bytes), "text/plain")},
            )
            assert res_rev.status_code == 200
            assert res_rev.json()["revision_created"] is True
            assert res_rev.json()["version_number"] == 2

            # Processa a revisão pendente e verifica que v2 está ativa
            await idx.index_project_file(fid, version_id=res_rev.json()["pending_version_id"])

            # Listagem leve não traz extracted_text por padrão
            lst = client.get(f"/api/projects/{pid}/files").json()
            assert len(lst) == 1
            assert "extracted_text" not in lst[0]
            assert lst[0]["index_status"] == "ready"
            assert lst[0]["version_number"] == 2
            assert lst[0]["original_available"] is True
            assert lst[0]["search_capability"] == "lexical_only"

            # Detalhes trazem o texto atualizado da v2 e o histórico de versões
            det = client.get(f"/api/projects/{pid}/files/{fid}/details").json()
            assert "180 reais" in det["extracted_text"]
            assert len(det["versions"]) == 2

            # Simula original ausente no disco -> endpoint /content entrega texto recuperado rotulado
            for p in (storage_dir / pid).glob("*"):
                p.unlink()
            lst_missing = client.get(f"/api/projects/{pid}/files").json()
            assert lst_missing[0]["original_available"] is False
            content_res = client.get(f"/api/projects/{pid}/files/{fid}/content")
            assert content_res.status_code == 200
            assert content_res.headers.get("X-Nexus-Recovered-Text") == "1"
            assert "180 reais" in content_res.text

            # 3. Se uma nova revisão v3 falhar na extração, v2 permanece ativa e consultável
            res_fail_rev = client.post(
                f"/api/projects/{pid}/files",
                files={"file": ("tabela.txt", io.BytesIO(b"\xff\xfe\x00\x00bad"), "application/octet-stream")},
            )
            # Mesmo que seja binário/inválido, force falha de extração na v3
            if res_fail_rev.status_code == 200 and res_fail_rev.json().get("pending_version_id"):
                bad_vid = res_fail_rev.json()["pending_version_id"]
                with patch("backend.attachments.extractors.extract_structured", AsyncMock(side_effect=RuntimeError("Falha simulada"))):
                    fail_idx = await idx.index_project_file(fid, version_id=bad_vid)
                    assert fail_idx["ok"] is False
                det_after_fail = client.get(f"/api/projects/{pid}/files/{fid}/details").json()
                assert det_after_fail["index_status"] == "ready"
                assert "180 reais" in det_after_fail["extracted_text"]

            # 4. Promoção de anexo do chat para o projeto reutilizando o original
            att_file = att_dir / "att_demo.txt"
            att_bytes = b"Contrato promovido do chat para o projeto."
            att_file.write_bytes(att_bytes)
            import backend.attachments.storage as att_storage
            monkeypatch.setattr(att_storage, "get_absolute_path", lambda _p: att_file)
            async with aiosqlite.connect(db_file) as db:
                await db.execute(
                    """INSERT INTO attachments (id, filename, mime_type, file_type, size_bytes, file_hash, storage_path, user_id)
                       VALUES ('att-promo-1', 'contrato.txt', 'text/plain', 'document', ?, ?, 'att_demo.txt', ?)""",
                    (len(att_bytes), hashlib.sha256(att_bytes).hexdigest(), uid),
                )
                await db.commit()
            promo_res = client.post(
                f"/api/projects/{pid}/files/from-attachment",
                json={"attachment_id": "att-promo-1"},
            )
            assert promo_res.status_code == 200
            assert promo_res.json()["filename"] == "contrato.txt"
            # Promover o mesmo anexo novamente detecta duplicata por hash (409)
            promo_dup = client.post(
                f"/api/projects/{pid}/files/from-attachment",
                json={"attachment_id": "att-promo-1"},
            )
            assert promo_dup.status_code == 409
    finally:
        app.dependency_overrides.clear()

    # Retomada após reinício: cria job 'pending' e chama recover_interrupted_project_jobs
    async with aiosqlite.connect(db_file) as db:
        fid_r = str(uuid.uuid4())
        vid_r = str(uuid.uuid4())
        jid_r = str(uuid.uuid4())
        p_disk = storage_dir / pid / "retomada.txt"
        p_disk.write_text("Texto pendente após reinício.", encoding="utf-8")
        await db.execute(
            """INSERT INTO project_files
               (id, project_id, filename, mime_type, raw_path, size_bytes, file_size, index_status, active_version_id, version_number)
               VALUES (?, ?, 'retomada.txt', 'text/plain', ?, 30, 30, 'pending', ?, 1)""",
            (fid_r, pid, str(p_disk), vid_r),
        )
        await db.execute(
            """INSERT INTO project_file_versions
               (id, project_file_id, version_number, raw_path, size_bytes, status)
               VALUES (?, ?, 1, ?, 30, 'pending')""",
            (vid_r, fid_r, str(p_disk)),
        )
        await db.execute(
            """INSERT INTO project_index_jobs
               (id, project_id, project_file_id, version_id, status)
               VALUES (?, ?, ?, ?, 'running')""",
            (jid_r, pid, fid_r, vid_r),
        )
        await db.commit()

    resumed = await idx.recover_interrupted_project_jobs(db_path=str(db_file))
    assert resumed >= 1
    import asyncio
    await asyncio.sleep(0.2)
    async with aiosqlite.connect(db_file) as db:
        async with db.execute("SELECT index_status FROM project_files WHERE id = ?", (fid_r,)) as cur:
            assert (await cur.fetchone())[0] == "ready"
        async with db.execute("SELECT COUNT(*) FROM file_chunks WHERE project_file_id = ?", (fid_r,)) as cur:
            assert (await cur.fetchone())[0] >= 1


@pytest.mark.asyncio
async def test_idempotent_repair_interleaved_synthesis_and_diagnostics(iso_db, monkeypatch):
    """
    - Executar o reparo duas vezes em base legada gera exatamente a mesma cobertura e contagens.
    - Duas conversas com horários intercalados mantêm os pares corretos na síntese.
    - Diagnóstico reporta contagens e cobertura precisas.
    """
    db_file, _storage_dir, _att_dir = iso_db
    uid = str(uuid.uuid4())
    pid = str(uuid.uuid4())
    ca_id = str(uuid.uuid4())
    cb_id = str(uuid.uuid4())

    monkeypatch.setattr(idx, "embed_texts_async", AsyncMock(side_effect=lambda texts: [None] * len(texts)))

    async with aiosqlite.connect(db_file) as db:
        await _seed_user_and_model(db, uid, "eva")
        await db.execute("INSERT INTO projects (id, user_id, name) VALUES (?, ?, 'Legado')", (pid, uid))
        await db.execute("INSERT INTO conversations (id, user_id, title, project_id) VALUES (?, ?, 'Chat Alpha', ?)", (ca_id, uid, pid))
        await db.execute("INSERT INTO conversations (id, user_id, title, project_id) VALUES (?, ?, 'Chat Beta', ?)", (cb_id, uid, pid))
        # Mensagens intercaladas no tempo entre Alpha e Beta
        await db.execute("INSERT INTO messages (id, conversation_id, role, content, created_at) VALUES ('u-a1', ?, 'user', 'Qual o motor do Alpha?', '2026-10-01T10:00:00')", (ca_id,))
        await db.execute("INSERT INTO messages (id, conversation_id, role, content, created_at) VALUES ('u-b1', ?, 'user', 'Qual a bateria do Beta?', '2026-10-01T10:01:00')", (cb_id,))
        await db.execute("INSERT INTO messages (id, conversation_id, role, content, created_at) VALUES ('a-a1', ?, 'assistant', 'Decidimos que o Alpha usa motor NEMA 17.', '2026-10-01T10:02:00')", (ca_id,))
        await db.execute("INSERT INTO messages (id, conversation_id, role, content, created_at) VALUES ('a-b1', ?, 'assistant', 'Decidimos que o Beta usa bateria LiFePO4.', '2026-10-01T10:03:00')", (cb_id,))
        await db.commit()

    r1 = await idx.repair_project_chat_index(pid, db_path=str(db_file))
    r2 = await idx.repair_project_chat_index(pid, db_path=str(db_file))
    assert r1["indexed_turns"] == 2
    assert r2["indexed_turns"] == 0
    assert r2["skipped_existing"] == 2

    async with aiosqlite.connect(db_file) as db:
        async with db.execute(
            "SELECT chat_session_id, chunk_text FROM chat_chunks WHERE project_id = ?", (pid,)
        ) as cur:
            chunks = await cur.fetchall()
    by_conv = {c[0]: c[1] for c in chunks}
    assert "NEMA 17" in by_conv[ca_id] and "LiFePO4" not in by_conv[ca_id]
    assert "LiFePO4" in by_conv[cb_id] and "NEMA 17" not in by_conv[cb_id]

    summary = await mj.maybe_synthesize_project_memory(pid, force=True)
    assert summary is not None
    assert "NEMA 17" in summary and "LiFePO4" in summary

    from backend.main import app
    from backend.auth import get_current_user
    app.dependency_overrides[get_current_user] = lambda: _auth_override(uid, "eva")
    try:
        with TestClient(app) as client:
            diag = client.get(f"/api/projects/{pid}/diagnostics")
            assert diag.status_code == 200
            d_json = diag.json()
            assert d_json["conversations_count"] == 2
            assert d_json["eligible_turns_count"] == 2
            assert d_json["indexed_turns_count"] == 2
            assert d_json["coverage_percent"] == 100.0
    finally:
        app.dependency_overrides.clear()
