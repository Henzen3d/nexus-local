import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.fusion.judge_context import (
    FusionBudgetExceededError,
    blind_and_permute_proposals,
    build_budgeted_judge_messages,
    build_judge_messages,
    deduplicate_search_rows,
    fit_proposer_messages_for_model,
    prepare_proposer_messages,
    select_judge_evidence,
    strip_private_reasoning,
)
from backend.fusion.orchestrator import _precisa_refinar, executar_fusion


def _make_fake_db(models_rows=None, judge_row=None, context_lengths=None):
    context_lengths = context_lengths or {}

    class FakeCursor:
        def __init__(self, rows):
            self._rows = rows
            self._idx = 0

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            pass

        async def fetchone(self):
            if self._idx < len(self._rows):
                r = self._rows[self._idx]
                self._idx += 1
                return r
            return None

        async def fetchall(self):
            return self._rows[:]

    class FakeExecute:
        def __init__(self, sql, params=()):
            if "fusion_models" in sql:
                self._cursor = FakeCursor(models_rows or [])
            elif "fusion_config" in sql:
                self._cursor = FakeCursor([judge_row] if judge_row else [])
            elif "FROM models" in sql and params:
                mid = params[0]
                ctx = context_lengths.get(mid)
                self._cursor = FakeCursor([(ctx, None)] if ctx is not None else [])
            else:
                self._cursor = FakeCursor([])

        def __await__(self):
            return self._cursor.__aenter__().__await__()

        async def __aenter__(self):
            return await self

        async def __aexit__(self, *a):
            pass

    class FakeDB:
        def execute(self, sql, params=(), **kwargs):
            return FakeExecute(sql, params)

        async def commit(self):
            pass

        async def close(self):
            pass

    return FakeDB()


def test_chat_py_preserva_history_nao_podado_para_fusion():
    source = Path("backend/routers/chat.py").read_text(encoding="utf-8")
    assert "fusion_history = copy.deepcopy(history) if fusion_mode else None" in source
    assert "if not fusion_mode:" in source


def test_multimodal_e_deepcopy_nao_mutam_history_nem_imagens():
    original_history = [
        {"role": "system", "content": "Instrução do projeto."},
        {
            "role": "user",
            "content": [
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}},
            ],
        },
    ]

    proposer_msgs = prepare_proposer_messages(
        original_history,
        original_prompt="",
        refined_prompt="Descreva a porta na imagem",
        critique_suffix="\n[CRITICA]",
    )
    judge_msgs = build_judge_messages(
        original_history,
        original_prompt="Descreva",
        blinded_proposals=[{"blind_label": "Resposta A", "response": "Porta de madeira.", "confidence": "alta"}],
        judge_system_prompt="Juiz customizado.",
        current_date="06/12/2026 18:00",
    )

    # Histórico original intocado (apenas image_url)
    assert len(original_history[1]["content"]) == 1
    assert original_history[1]["content"][0]["type"] == "image_url"

    # Juiz recebeu image_url + novo bloco de texto com as propostas
    judge_parts = judge_msgs[-1]["content"]
    assert isinstance(judge_parts, list)
    assert judge_parts[0]["image_url"]["url"] == "data:image/png;base64,AAA"
    text_parts = [p["text"] for p in judge_parts if p.get("type") == "text"]
    assert len(text_parts) == 1
    assert "Resposta A" in text_parts[0]
    assert "Descreva a porta na imagem" not in text_parts[0]
    assert "Instrução do projeto." in judge_msgs[0]["content"]
    assert "Juiz customizado." in judge_msgs[0]["content"]
    assert "<propostas_modelos>" in text_parts[0]

    # Proposer tem texto próprio sem afetar o Juiz
    assert len(proposer_msgs[1]["content"]) == 2


def test_precisa_refinar_evita_falsos_positivos_cross_language():
    history = [
        {"role": "user", "content": "Estou reformando minha casa."},
        {"role": "assistant", "content": "Ótimo, como posso ajudar?"},
        {"role": "user", "content": "Qual a altura das portas?"},
    ]
    assert _precisa_refinar("Qual a altura das portas?", history) is False
    assert _precisa_refinar("¿Cuál es la altura de las puertas?", history) is False
    assert _precisa_refinar("Quelle est la hauteur des portes ?", history) is False
    assert _precisa_refinar("What is the height of the doors?", history) is False
    assert _precisa_refinar("Wie hoch sind die Türen?", history) is False

    # Follow-ups referenciais DEVEM acionar refine
    assert _precisa_refinar("E a altura delas?", history) is True
    assert _precisa_refinar("Explique isso melhor", history) is True
    assert _precisa_refinar("What about that?", history) is True
    assert _precisa_refinar("Wie hoch ist das?", history) is True
    assert _precisa_refinar("Qu'en est-il de cela ?", history) is True


def test_select_judge_evidence_exclui_thinking_e_preserva_meio_critico():
    intro = "Introdução geral sobre o tópico analisado. " * 20
    middle_noise = "Texto de preenchimento sem números ou ressalvas relevantes. " * 90
    middle_critical = (
        "Porém, há uma ressalva importante: a taxa efetiva foi de 14,75% em 2025 [2], "
        "conforme relatório oficial https://example.com/relatorio."
    )
    outro = "Conclusão final resumida sobre o tema."
    raw = (
        "<think>Raciocínio privado secreto que não deve ir ao Juiz.</think>\n"
        f"{intro}\n\n{middle_noise}\n\n{middle_critical}\n\n{middle_noise}\n\n{outro}"
    )

    cleaned = strip_private_reasoning(raw)
    assert "Raciocínio privado secreto" not in cleaned

    selected = select_judge_evidence(raw, limit=4000)
    assert len(selected) <= 4000
    assert "Raciocínio privado secreto" not in selected
    assert "14,75%" in selected
    assert "[2]" in selected
    assert "ressalva" in selected.lower()
    assert "Conclusão final" in selected


def test_deduplicate_search_rows_preserva_urls_unicas():
    rows = [
        {"title": "Fonte A", "url": "https://example.com/a/", "snippet": "Curto"},
        {"title": "Fonte A dup", "url": "https://example.com/a", "snippet": "Resumo bem mais completo sobre A"},
        {"title": "Fonte B", "url": "https://example.com/b", "snippet": "Dados de B"},
    ]
    deduped = deduplicate_search_rows(rows)
    assert len(deduped) == 2
    assert deduped[0]["snippet"] == "Resumo bem mais completo sobre A"
    assert deduped[1]["url"] == "https://example.com/b"


def test_blind_and_permute_proposals_reprodutivel():
    proposals = [
        {"model_id": "gpt-4o", "response": "R1"},
        {"model_id": "claude-3.5", "response": "R2"},
        {"model_id": "gemini-2.5", "response": "R3"},
    ]
    p1 = blind_and_permute_proposals(proposals, seed_key="turn-123")
    p2 = blind_and_permute_proposals(proposals, seed_key="turn-123")
    assert [x["blind_label"] for x in p1] == ["Resposta A", "Resposta B", "Resposta C"]
    assert [x["model_id"] for x in p1] == [x["model_id"] for x in p2]


@pytest.mark.asyncio
async def test_budget_exceeded_rejeita_antes_de_despachar():
    db = _make_fake_db(context_lengths={"small-model": 1024})
    huge_msgs = [
        {"role": "system", "content": "Sistema " * 300},
        {"role": "user", "content": "Pergunta essencial " * 400},
    ]
    with pytest.raises(FusionBudgetExceededError):
        await fit_proposer_messages_for_model(
            db,
            huge_msgs,
            model_id="small-model",
            provider_id="fake",
        )

    with pytest.raises(FusionBudgetExceededError):
        await build_budgeted_judge_messages(
            db,
            huge_msgs,
            judge_model_id="small-model",
            judge_provider_id="fake",
            original_prompt="Pergunta",
            blinded_proposals=[{"blind_label": "Resposta A", "response": "Ok"}],
            judge_system_prompt="Juiz",
            current_date="06/12/2026 18:00",
        )


@pytest.mark.asyncio
async def test_executar_fusion_blinded_preserva_pergunta_original_e_atribuicao():
    sent = []
    provider_calls = []

    class FakeWS:
        async def send_json(self, obj):
            sent.append(obj)

    async def fake_stream(**kwargs):
        provider_calls.append(kwargs)
        model = kwargs.get("model")
        if model == "judge-m":
            yield "Síntese final consolidada."
        elif "NENHUMA" in str(kwargs.get("messages")):
            yield "NENHUMA"
        else:
            yield "Conteúdo neutro da proposta\n[CONFIANCA: alta — dados claros]"

    fake_provider = MagicMock()
    fake_provider.stream_chat = fake_stream

    def fake_resolve(mid, *a, **kw):
        r = MagicMock()
        r.model_id = mid
        r.provider_id = f"prov-{mid}"
        r.was_failover = False
        r.original_model_id = None
        return r

    fake_db = _make_fake_db(
        models_rows=[
            ("id-1", "prov-m1", "model-alpha", 0),
            ("id-2", "prov-m2", "model-beta", 1),
        ],
        judge_row=("prov-j", "judge-model", "Juiz personalizado.", 1, 0),
    )

    with patch("backend.fusion.orchestrator.get_provider", new=AsyncMock(return_value=fake_provider)), \
         patch("backend.fusion.orchestrator.get_model_name", side_effect=lambda mid, *a, **kw: "judge-m" if mid == "judge-model" else mid), \
         patch("backend.fusion.orchestrator._precisa_refinar", return_value=True), \
         patch("backend.fusion.orchestrator._refinar_pergunta", new=AsyncMock(return_value="Pergunta REFINADA para proposers")), \
         patch("backend.ranking.failover.resolve_model_with_failover", side_effect=fake_resolve), \
         patch("backend.fusion.orchestrator.check_and_deactivate_model", return_value=None), \
         patch("backend.fusion.orchestrator.detect_artifacts", return_value=(None, [])), \
         patch("backend.fusion.orchestrator.save_artifact"), \
         patch("backend.web_search.get_web_search_config", new=AsyncMock(return_value={"enabled": False})), \
         patch("backend.fusion.orchestrator.get_db", return_value=fake_db):

        history = [
            {"role": "system", "content": "Regra do projeto."},
            {"role": "user", "content": "Pergunta ORIGINAL do usuario"},
        ]
        result = await executar_fusion(
            prompt="Pergunta ORIGINAL do usuario",
            history=history,
            websocket=FakeWS(),
            conversation_id="conv-f05",
            user_id="user-1",
            turn_id="turn-f05-1",
        )

    assert result.outcome == "success"
    # Histórico original não mutado
    assert history[1]["content"] == "Pergunta ORIGINAL do usuario"

    # Atribuição real preservada nos eventos e resultado
    done_statuses = [m for m in sent if m.get("type") == "fusion_status" and m.get("status") == "done"]
    assert {s["model_id"] for s in done_statuses} == {"model-alpha", "model-beta"}
    assert {p["model_id"] for p in result.positions} == {"model-alpha", "model-beta"}

    # Chamada do Juiz recebeu pergunta ORIGINAL, rótulos neutros e NÃO recebeu nomes reais dos modelos
    judge_call = provider_calls[-1]
    judge_msgs_str = str(judge_call["messages"])
    assert "Pergunta ORIGINAL do usuario" in judge_msgs_str
    assert "Pergunta REFINADA para proposers" not in judge_msgs_str
    assert "Resposta A" in judge_msgs_str
    assert "Resposta B" in judge_msgs_str
    assert "model-alpha" not in judge_msgs_str
    assert "model-beta" not in judge_msgs_str
    assert "Regra do projeto." in judge_msgs_str
    assert "Juiz personalizado." in judge_msgs_str
