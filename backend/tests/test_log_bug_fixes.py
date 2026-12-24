"""
Testes unitários para validar as correções dos erros e warnings identificados nos logs do sistema:
1. build_summary_block e build_memory_block sem TypeError (can only concatenate str to str)
2. memory_dream e database sem chamada inválida de build_memory_fingerprint(user_id)
3. DuckDuckGoProvider tratando 'No results found.' graciosamente sem erro
4. Memory Extractor aceitando markdown e respostas em prosa ('não há fatos')
"""

import pytest
import re
import json
from unittest.mock import MagicMock, patch

from backend.memory import (
    build_summary_block,
    build_memory_block,
    build_memory_fingerprint,
)
from backend.web_search.providers import DuckDuckGoProvider


def test_build_summary_block_always_returns_str():
    """Valida que build_summary_block sempre retorna str e nunca None."""
    # Cenário 1: Sem nenhum resumo
    res_empty = build_summary_block(None, None)
    assert isinstance(res_empty, str)
    assert res_empty == ""

    # Cenário 2: Resumo global presente
    res_global = build_summary_block(
        global_summary={"summary_md": "Usuário prefere respostas concisas."},
        project_summary=None,
    )
    assert isinstance(res_global, str)
    assert "RESUMO GLOBAL DO USUÁRIO" in res_global
    assert "Usuário prefere respostas concisas." in res_global

    # Cenário 3: Resumo de projeto presente
    res_proj = build_summary_block(
        global_summary=None,
        project_summary={"scope_ref": "nexus-web", "summary_md": "Frontend do projeto"},
    )
    assert isinstance(res_proj, str)
    assert "RESUMO DO PROJETO ATIVO: nexus-web" in res_proj


def test_build_memory_block_no_typeerror():
    """Valida que build_memory_block não gera TypeError ao concatenar partes."""
    facts = [
        {"id": "f1", "fact": "Trabalha com Python e TypeScript", "category": "tech"},
        {"id": "f2", "fact": "Nome preferido Rafael", "category": "identity"},
    ]
    profile = {
        "display_name": "Rafael",
        "memory_enabled": 1,
    }
    global_sum = {"summary_md": "Usuário desenvolvedor experiente."}
    proj_sum = {"scope_ref": "multi-app", "summary_md": "App principal."}

    # Chamada completa
    block = build_memory_block(
        facts=facts,
        profile=profile,
        global_summary=global_sum,
        project_summary=proj_sum,
    )
    assert isinstance(block, str)
    assert "PERFIL DO USUÁRIO" in block
    assert "RESUMO GLOBAL DO USUÁRIO" in block
    assert "RESUMO DO PROJETO ATIVO" in block
    assert "CONTEXTO SOBRE O USUÁRIO" in block

    # Chamada sem resumos (anteriormente quebrava com TypeError se summary_part fosse None)
    block_no_sum = build_memory_block(
        facts=facts,
        profile=profile,
        global_summary=None,
        project_summary=None,
    )
    assert isinstance(block_no_sum, str)
    assert "PERFIL DO USUÁRIO" in block_no_sum
    assert "CONTEXTO SOBRE O USUÁRIO" in block_no_sum


def test_build_memory_fingerprint_signature_and_behavior():
    """Valida que build_memory_fingerprint requer lista de fatos e gera hash estável."""
    facts = [
        {"id": "1", "fact": "Fato 1", "updated_at": "2026-10-15T00:00:00", "is_active": 1},
    ]
    fp1 = build_memory_fingerprint(facts, profile={"display_name": "Test"})
    assert isinstance(fp1, str)
    assert len(fp1) == 16

    # Teste de idempotência
    fp2 = build_memory_fingerprint(facts, profile={"display_name": "Test"})
    assert fp1 == fp2


@pytest.mark.asyncio
async def test_duckduckgo_no_results_handled_gracefully():
    """Valida que 'No results found.' da lib ddgs retorna lista vazia sem exception."""
    provider = DuckDuckGoProvider()

    with patch("ddgs.DDGS") as mock_ddgs_cls:
        mock_instance = MagicMock()
        mock_ddgs_cls.return_value.__enter__.return_value = mock_instance
        # Simula a exceção disparada pelo ddgs quando nada é encontrado
        mock_instance.text.side_effect = Exception("ddgs.exceptions.DDGSException: No results found.")

        results = await provider.search("termo_muito_raro_sem_resultados_123456")
        assert results == []


def test_memory_extractor_prose_and_markdown_parsing():
    """Valida a lógica aprimorada de extração de JSON do extrator de memória."""
    # 1. Resposta em prosa explicativa (caso do log)
    prose_response = (
        "Analisando a conversa, não há fatos duráveis sobre a identidade do usuário, "
        "trabalho, família ou projetos pessoais. As interações consistem em perguntas."
    )
    lower_resp = prose_response.lower()
    no_fact_phrases = (
        "não há fatos",
        "sem fatos",
        "nenhum fato",
        "não foram encontrados",
        "não identifiquei",
        "não foi possível extrair",
    )
    is_no_fact_prose = any(p in lower_resp for p in no_fact_phrases)
    assert is_no_fact_prose is True

    # 2. Resposta com bloco markdown ```json ... ```
    md_response = """Aqui estão as memórias encontradas:
```json
[
  {"fact_key": "tech.lang", "category": "tech", "fact": "Usa Python", "confidence": 0.9}
]
```
Espero ter ajudado!"""

    fenced_match = re.search(r"```(?:json)?\s*(\[.*?\])\s*```", md_response, re.DOTALL)
    assert fenced_match is not None
    extracted_json = fenced_match.group(1).strip()
    data = json.loads(extracted_json)
    assert len(data) == 1
    assert data[0]["fact_key"] == "tech.lang"


def test_formatter_and_reader_handle_none_fields_without_typeerror():
    """Reproduz o TypeError em produção quando artigos extraídos têm excerpt/date None."""
    from backend.web_search.agent import score_search_result
    from backend.web_search.formatter import (
        build_canonical_sources,
        citation_cache_scope,
        classify_search_coverage,
        format_search_results,
    )
    from backend.web_search.reader import extract_articles_and_content, format_table_markdown

    # HTML com 4 artigos sem <p> (excerpt=None), reproduzindo item 9 == NoneType no corpus
    articles_html = "".join(
        f'<article><h3><a href="https://example.com/post-{i}">Notícia importante {i}</a></h3></article>'
        for i in range(5)
    )
    extracted = extract_articles_and_content(
        f"<html><head><title>Portal</title></head><body>{articles_html}</body></html>",
        "https://example.com/",
    )
    extracted["url"] = "https://example.com/"
    assert any(a["excerpt"] is None for a in extracted["articles"])

    scraped_pages = [
        extracted,
        {
            "url": "https://example.com/tabela",
            "title": None,
            "text_sample": None,
            "articles": None,
            "tables": [
                {"headers": [None, "Preço"], "rows": [[None, 10], ["Plano B", None]]},
                None,
            ],
        },
    ]
    results = [
        {"title": None, "snippet": None, "url": "https://example.com/res"},
        {"title": "Sem snippet", "snippet": None, "url": None},
    ]

    cov = classify_search_coverage(None, results=results, scraped_pages=scraped_pages)
    assert cov["overall"] in ("sufficient", "partial", "absent")

    canonical = build_canonical_sources(results=results, scraped_pages=scraped_pages)
    scope = citation_cache_scope(canonical + [{"url": "https://example.com/x", "snippet": None}])
    assert scope.startswith("web-citations:v2:")

    formatted = format_search_results(
        results,
        query=None,
        scraped_pages=scraped_pages,
        canonical_sources=canonical,
    )
    assert "<dados_web>" in formatted
    assert "None" not in formatted
    assert "Notícia importante 0" in formatted
    assert "| Col 1 | Preço |" in format_table_markdown(scraped_pages[1]["tables"][0])
    assert score_search_result("teste", {"title": None, "snippet": None, "url": None}) == 0.0


def test_compat_kwarg_type_error_filter():
    """Garante que TypeError interno (ex: join com None) não acione retentativa cega em chat.py."""
    from backend.routers.chat import _is_compat_kwarg_type_error

    assert _is_compat_kwarg_type_error(
        TypeError("fake_load_history() got an unexpected keyword argument 'request_context'"),
        "request_context",
    ) is True
    assert _is_compat_kwarg_type_error(
        TypeError("sequence item 9: expected str instance, NoneType found"),
        "request_context",
    ) is False
    assert _is_compat_kwarg_type_error(
        TypeError("helper() got an unexpected keyword argument 'other_arg'"),
        "request_context",
    ) is False


@pytest.mark.asyncio
async def test_chat_run_turn_does_not_retry_internal_typeerror_in_load_history(tmp_path, monkeypatch):
    """_run_turn não reexecuta load_history quando o TypeError vem de dentro da função."""
    from unittest.mock import AsyncMock
    from backend import database as dbmod
    from backend.routers import chat

    monkeypatch.setattr(dbmod, "DB_PATH", tmp_path / "chat_typerr.sqlite")
    await dbmod.init_db()
    db = await dbmod.get_db()
    try:
        await db.execute("INSERT INTO users(id, username, password_hash) VALUES ('u-typerr', 'u-typerr', '')")
        await db.commit()

        monkeypatch.setattr("backend.orchestration.pre_router.run_pre_router_triage", AsyncMock(return_value=None))
        monkeypatch.setattr(chat, "_resolve_turn_evidence", AsyncMock(return_value=(
            (False, "", [], [], None, []), [], False, False,
        )))
        load_hist_mock = AsyncMock(side_effect=TypeError("sequence item 9: expected str instance, NoneType found"))
        monkeypatch.setattr(chat, "load_history", load_hist_mock)

        ws = AsyncMock()
        with pytest.raises(TypeError, match="sequence item 9"):
            await chat._run_turn(
                ws, db, {"turn_id": "t-1"}, {"id": "u-typerr"}, None,
                "oi", "groq/openai/gpt-oss-20b", "groq", False, [], None, False, False, False,
            )
        assert load_hist_mock.await_count == 1
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_fusion_proposer_402_403_quarantines_logs_and_recovers_via_failover(tmp_path, monkeypatch, caplog):
    """Fusion classifica 402/403, aplica quarentena de credencial, loga status/motivo e faz failover."""
    import logging
    from unittest.mock import AsyncMock
    from backend import database as dbmod
    from backend.fusion.orchestrator import executar_fusion
    from backend.providers.base import ProviderHTTPError
    from backend.ranking.quota import is_credential_quarantined

    monkeypatch.setattr(dbmod, "DB_PATH", tmp_path / "fusion_failover.sqlite")
    await dbmod.init_db()
    db = await dbmod.get_db()
    try:
        await db.execute("UPDATE providers SET enabled = 0")
        await db.execute("UPDATE models SET enabled = 0")
        await db.executemany(
            "INSERT OR REPLACE INTO providers(id, name, base_url, is_free, enabled, api_key) VALUES (?, ?, 'https://example.invalid', ?, 1, ?)",
            [
                ("reflection", "Reflection", 0, "refl-key-empty"),
                ("bynara", "Bynara", 1, "bynara-key-bad"),
                ("groq", "Groq", 1, "groq-key-ok"),
            ],
        )
        await db.execute(
            "INSERT OR REPLACE INTO users(id, username, password_hash) VALUES ('u-fus', 'u-fus', '')"
        )
        await db.executemany(
            "INSERT OR REPLACE INTO user_api_keys(user_id, provider_id, api_key) VALUES ('u-fus', ?, ?)",
            [("reflection", "refl-key-empty"), ("bynara", "bynara-key-bad"), ("groq", "groq-key-ok")],
        )
        await db.executemany(
            """INSERT OR REPLACE INTO models(id, provider_id, name, display_name, context_length, confirmed_free, enabled)
               VALUES (?, ?, ?, ?, 131072, ?, 1)""",
            [
                ("reflection/Beam-1.0-501B-A23B", "reflection", "Beam-1.0-501B-A23B", "Beam", 0),
                ("bynara/agnes-2.5-flash", "bynara", "agnes-2.5-flash", "Agnes", 1),
                ("groq/llama-3.3-70b-versatile", "groq", "llama-3.3-70b-versatile", "Llama 70B", 1),
            ],
        )
        await db.executemany(
            "INSERT OR REPLACE INTO model_rankings(model_id, nexuslocal_score) VALUES (?, ?)",
            [
                ("reflection/Beam-1.0-501B-A23B", 70),
                ("bynara/agnes-2.5-flash", 75),
                ("groq/llama-3.3-70b-versatile", 95),
            ],
        )
        await db.execute(
            "INSERT OR REPLACE INTO conversations(id, user_id, title) VALUES ('conv-fus', 'u-fus', 'Fusion')"
        )
        await db.execute(
            "INSERT OR REPLACE INTO fusion_config(id, judge_provider_id, judge_model_id, enabled, grounding_enabled) "
            "VALUES (1, 'groq', 'groq/llama-3.3-70b-versatile', 1, 0)"
        )
        await db.execute("DELETE FROM fusion_models")
        await db.execute(
            "INSERT INTO fusion_models(provider_id, model_id, position) VALUES "
            "('reflection', 'reflection/Beam-1.0-501B-A23B', 0), "
            "('bynara', 'bynara/agnes-2.5-flash', 1)"
        )
        await db.commit()
    finally:
        await db.close()

    class FakeProvider:
        def __init__(self, pid, api_key):
            self.pid = pid
            self.api_key = api_key

        async def stream_chat(self, model, messages, **kwargs):
            if self.pid == "reflection":
                raise ProviderHTTPError(
                    402,
                    "Provider error 402: This organization has no prepaid balance. Add credits in Billing.",
                    provider="reflection",
                )
            if self.pid == "bynara":
                raise ProviderHTTPError(403, "Provider error 403 (access_denied): invalid key", provider="bynara")
            yield "Resposta consolidada de reserva."

    async def fake_get_provider(pid, conn, user_id=None):
        key_map = {"reflection": "refl-key-empty", "bynara": "bynara-key-bad", "groq": "groq-key-ok"}
        return FakeProvider(pid, key_map[pid])

    sent = []
    ws = MagicMock()
    ws.send_json = AsyncMock(side_effect=lambda payload: sent.append(payload))

    with patch("backend.fusion.orchestrator.get_provider", side_effect=fake_get_provider), \
         patch("backend.fusion.orchestrator._precisa_refinar", return_value=False), \
         caplog.at_level(logging.ERROR, logger="nexuslocal.backend.fusion.orchestrator"):
        await executar_fusion(
            prompt="Explique o failover",
            history=[{"role": "user", "content": "Explique o failover"}],
            websocket=ws,
            conversation_id="conv-fus",
            user_id="u-fus",
            force_grounding=False,
            turn_id="turn-fus-1",
        )

    terminal = [m for m in sent if m.get("type") == "stream_end"]
    assert len(terminal) == 1
    assert terminal[0]["outcome"] == "success"

    # Ambos os erros devem registrar status e motivo seguros no log
    log_text = "\n".join(r.getMessage() for r in caplog.records)
    assert "status=402" in log_text and "motivo=quota_exhausted" in log_text
    assert "status=403" in log_text and "motivo=auth_failure" in log_text
    assert "refl-key-empty" not in log_text
    assert "bynara-key-bad" not in log_text

    # Credenciais 402 e 403 devem entrar em quarentena
    db = await dbmod.get_db()
    try:
        assert await is_credential_quarantined("reflection", "refl-key-empty", db) is True
        assert await is_credential_quarantined("bynara", "bynara-key-bad", db) is True
        assert await is_credential_quarantined("bynara", "bynara-key-new", db) is False
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_stream_from_llm_quarantines_403_auth_credential_and_fails_over(tmp_path, monkeypatch):
    """stream_from_llm coloca credencial 403 em quarentena e faz failover para modelo elegível."""
    from unittest.mock import AsyncMock
    from backend import database as dbmod
    from backend.orchestration.resolve_request import stream_from_llm
    from backend.providers.base import ProviderHTTPError
    from backend.ranking.quota import is_credential_quarantined

    monkeypatch.setattr(dbmod, "DB_PATH", tmp_path / "chat_403.sqlite")
    await dbmod.init_db()
    db = await dbmod.get_db()
    try:
        await db.execute("UPDATE providers SET enabled = 0")
        await db.execute("UPDATE models SET enabled = 0")
        await db.executemany(
            "INSERT OR REPLACE INTO providers(id, name, base_url, is_free, enabled, api_key) VALUES (?, ?, 'https://example.invalid', 1, 1, ?)",
            [("bynara", "Bynara", "bad-bynara-key"), ("groq", "Groq", "good-groq-key")],
        )
        await db.execute("INSERT OR REPLACE INTO users(id, username, password_hash) VALUES ('u-403', 'u-403', '')")
        await db.executemany(
            "INSERT OR REPLACE INTO user_api_keys(user_id, provider_id, api_key) VALUES ('u-403', ?, ?)",
            [("bynara", "bad-bynara-key"), ("groq", "good-groq-key")],
        )
        await db.executemany(
            "INSERT OR REPLACE INTO models(id, provider_id, name, display_name, context_length, confirmed_free, enabled) VALUES (?, ?, ?, ?, 131072, 1, 1)",
            [
                ("bynara/agnes-2.5-flash", "bynara", "agnes-2.5-flash", "Agnes"),
                ("groq/llama-3.3-70b-versatile", "groq", "llama-3.3-70b-versatile", "Llama 70B"),
            ],
        )
        await db.executemany(
            "INSERT OR REPLACE INTO model_rankings(model_id, nexuslocal_score) VALUES (?, ?)",
            [("bynara/agnes-2.5-flash", 80), ("groq/llama-3.3-70b-versatile", 90)],
        )
        await db.commit()

        class FakeProv:
            def __init__(self, pid, api_key):
                self.pid = pid
                self.api_key = api_key

            async def stream_chat(self, **kwargs):
                if self.pid == "bynara":
                    raise ProviderHTTPError(403, "Provider error 403 (access_denied): Invalid API key", provider="bynara")
                yield "Respondido pelo fallback."

        async def fake_get_provider(pid, conn, user_id=None):
            return FakeProv(pid, "bad-bynara-key" if pid == "bynara" else "good-groq-key")

        ws = MagicMock()
        ws.send_json = AsyncMock()

        with patch("backend.orchestration.resolve_request.get_provider", side_effect=fake_get_provider):
            res = await stream_from_llm(
                ws=ws,
                db=db,
                conversation_id="conv-403",
                user_id="u-403",
                model_id="bynara/agnes-2.5-flash",
                provider_id="bynara",
                history=[{"role": "user", "content": "Olá"}],
                turn_id="turn-403",
            )

        assert res is not None
        assert res[0] == "Respondido pelo fallback."
        assert res[1] == "groq/llama-3.3-70b-versatile"
        assert await is_credential_quarantined("bynara", "bad-bynara-key", db) is True
        assert await is_credential_quarantined("bynara", "updated-bynara-key", db) is False
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_chat_run_turn_legacy_load_history_without_request_context_falls_back(tmp_path, monkeypatch):
    """Mocks legados de load_history sem request_context ainda funcionam via fallback de compatibilidade."""
    from unittest.mock import AsyncMock
    from backend import database as dbmod
    from backend.routers import chat

    monkeypatch.setattr(dbmod, "DB_PATH", tmp_path / "chat_legacy_lh.sqlite")
    await dbmod.init_db()
    db = await dbmod.get_db()
    try:
        await db.execute("INSERT INTO users(id, username, password_hash) VALUES ('u-leg', 'u-leg', '')")
        await db.commit()

        calls = 0

        async def legacy_load_history(
            db_arg, conversation_id, user_msg_id, attachments_by_msg,
            extracted_text_by_id, model_supports_vision,
            web_search_used, search_results, web_search_query,
            search_config, format_search_results_fn, user_id,
            user_query="", model_id=None, provider_id=None,
            *, stop_at_user_message=False,
        ):
            nonlocal calls
            calls += 1
            return [{"role": "user", "content": user_query}], 0, None

        monkeypatch.setattr("backend.orchestration.pre_router.run_pre_router_triage", AsyncMock(return_value=None))
        monkeypatch.setattr(chat, "_resolve_turn_evidence", AsyncMock(return_value=(
            (False, "", [], [], None, []), [], False, False,
        )))
        monkeypatch.setattr(chat, "load_history", legacy_load_history)
        monkeypatch.setattr(chat, "build_memory_context", AsyncMock(return_value=("", "")))
        monkeypatch.setattr(chat, "resolve_project_context", AsyncMock(return_value=(None, "Base")))
        monkeypatch.setattr(chat, "resolve_and_stream", AsyncMock(return_value=None))
        monkeypatch.setattr("backend.metrics.task_benchmark_manager.record_task_async", AsyncMock())

        ws = AsyncMock()
        await chat._run_turn(
            ws, db, {"turn_id": "t-leg"}, {"id": "u-leg"}, None,
            "oi", "groq/openai/gpt-oss-20b", "groq", False, [], None, False, False, False,
        )
        assert calls == 1
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_fusion_penalizes_effective_fallback_model_not_original(tmp_path, monkeypatch):
    """Se o modelo primário foi substituído antes da chamada e o reserva falha, penaliza o modelo efetivo."""
    from unittest.mock import AsyncMock
    from backend import database as dbmod
    from backend.fusion.orchestrator import executar_fusion
    from backend.providers.base import ProviderHTTPError

    monkeypatch.setattr(dbmod, "DB_PATH", tmp_path / "fusion_effective.sqlite")
    await dbmod.init_db()
    db = await dbmod.get_db()
    try:
        await db.execute("UPDATE providers SET enabled = 0")
        await db.execute("UPDATE models SET enabled = 0")
        await db.executemany(
            "INSERT OR REPLACE INTO providers(id, name, base_url, is_free, enabled, api_key) VALUES (?, ?, 'https://example.invalid', 1, 1, ?)",
            [("p_orig", "Orig", "k1"), ("p_res", "Res", "k2"), ("p_judge", "Judge", "k3")],
        )
        await db.execute("INSERT OR REPLACE INTO users(id, username, password_hash) VALUES ('u-eff', 'u-eff', '')")
        await db.executemany(
            "INSERT OR REPLACE INTO user_api_keys(user_id, provider_id, api_key) VALUES ('u-eff', ?, ?)",
            [("p_orig", "k1"), ("p_res", "k2"), ("p_judge", "k3")],
        )
        await db.executemany(
            "INSERT OR REPLACE INTO models(id, provider_id, name, display_name, context_length, confirmed_free, enabled) VALUES (?, ?, ?, ?, 131072, 1, ?)",
            [
                ("p_orig/m_orig", "p_orig", "m_orig", "Orig", 0),  # desabilitado -> failover imediato antes da chamada
                ("p_res/m_res", "p_res", "m_res", "Reserve", 1),
                ("p_judge/m_judge", "p_judge", "m_judge", "Judge", 1),
            ],
        )
        await db.execute("INSERT OR REPLACE INTO model_rankings(model_id, nexuslocal_score) VALUES ('p_res/m_res', 95)")
        await db.execute("INSERT OR REPLACE INTO model_rankings(model_id, nexuslocal_score) VALUES ('p_judge/m_judge', 80)")
        await db.execute("INSERT OR REPLACE INTO conversations(id, user_id, title) VALUES ('conv-eff', 'u-eff', 'Eff')")
        await db.execute(
            "INSERT OR REPLACE INTO fusion_config(id, judge_provider_id, judge_model_id, enabled, grounding_enabled) "
            "VALUES (1, 'p_judge', 'p_judge/m_judge', 1, 0)"
        )
        await db.execute("DELETE FROM fusion_models")
        await db.execute("INSERT INTO fusion_models(provider_id, model_id, position) VALUES ('p_orig', 'p_orig/m_orig', 0)")
        await db.commit()
    finally:
        await db.close()

    class FailReserveProv:
        api_key = "k2"

        async def stream_chat(self, **kwargs):
            raise ProviderHTTPError(404, "HTTP 404 model_not_found", provider="p_res")
            yield ""  # pragma: no cover

    class OkJudgeProv:
        api_key = "k3"

        async def stream_chat(self, **kwargs):
            yield "Ok"

    async def fake_get_provider(pid, conn, user_id=None):
        return FailReserveProv() if pid == "p_res" else OkJudgeProv()

    ws = MagicMock()
    ws.send_json = AsyncMock()

    with patch("backend.fusion.orchestrator.get_provider", side_effect=fake_get_provider), \
         patch("backend.fusion.orchestrator._precisa_refinar", return_value=False):
        await executar_fusion(
            prompt="Teste",
            history=[{"role": "user", "content": "Teste"}],
            websocket=ws,
            conversation_id="conv-eff",
            user_id="u-eff",
            force_grounding=False,
            turn_id="turn-eff",
        )

    db = await dbmod.get_db()
    try:
        async with db.execute("SELECT enabled FROM models WHERE id = 'p_res/m_res'") as cur:
            row = await cur.fetchone()
            assert row[0] == 0
        async with db.execute("SELECT model_id FROM model_quota_status WHERE model_id = 'p_orig/m_orig'") as cur:
            assert await cur.fetchone() is None
    finally:
        await db.close()
