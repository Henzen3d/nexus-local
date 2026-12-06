"""Testes do experimento condicional de atalho para saudações puras no Fusion (F-09)."""

from __future__ import annotations

import uuid
from unittest.mock import patch

import aiosqlite
import pytest

from backend import database as db_mod
from backend.fusion import orchestrator as orch_mod
from backend.fusion.metrics import capture_fusion_metrics
from backend.fusion.orchestrator import executar_fusion, is_fusion_trivial_greeting
from backend.ranking.admission import admission_controller
from backend.ranking.health_registry import health_registry
from backend.ranking.token_bucket import token_bucket_manager


async def _seed_f09_db(db_path) -> str:
    await db_mod.init_db()
    conv_id = str(uuid.uuid4())
    async with aiosqlite.connect(db_path) as db:
        await db.execute("UPDATE providers SET enabled = 0")
        await db.execute("UPDATE models SET enabled = 0")
        await db.execute("INSERT OR REPLACE INTO users(id, username, password_hash) VALUES ('u-f09', 'u', 'h')")
        await db.executemany(
            "INSERT OR REPLACE INTO providers(id, name, base_url, is_free, enabled, api_key) VALUES (?, ?, 'https://example.invalid', 1, 1, 'k')",
            [("p1", "P1"), ("p2", "P2"), ("p_judge", "PJ")],
        )
        await db.executemany(
            "INSERT OR REPLACE INTO user_api_keys(user_id, provider_id, api_key) VALUES ('u-f09', ?, 'k')",
            [("p1",), ("p2",), ("p_judge",)],
        )
        await db.executemany(
            "INSERT OR REPLACE INTO models(id, provider_id, name, display_name, context_length, confirmed_free, enabled) VALUES (?, ?, ?, ?, 131072, 1, 1)",
            [("p1/m1", "p1", "m1", "M1"), ("p2/m2", "p2", "m2", "M2"), ("p_judge/m_judge", "p_judge", "m_judge", "Judge")],
        )
        await db.execute(
            "INSERT OR REPLACE INTO conversations(id, user_id, title) VALUES (?, 'u-f09', 'F09')",
            (conv_id,),
        )
        await db.execute(
            "INSERT OR REPLACE INTO fusion_config(id, judge_provider_id, judge_model_id, enabled, grounding_enabled) VALUES (1, 'p_judge', 'p_judge/m_judge', 1, 0)"
        )
        await db.execute("DELETE FROM fusion_models")
        await db.execute("INSERT INTO fusion_models(provider_id, model_id, position) VALUES ('p1', 'p1/m1', 0), ('p2', 'p2/m2', 1)")
        await db.commit()
    return conv_id


@pytest.fixture(autouse=True)
def _cleanup():
    token_bucket_manager.reset()
    admission_controller.reset()
    health_registry._records.clear()
    yield
    token_bucket_manager.reset()
    admission_controller.reset()
    health_registry._records.clear()


def test_f09_greeting_classifier_pt_en_es_and_counterexamples():
    """Saudações puras em PT/EN/ES são reconhecidas; contraexemplos mantêm o painel."""
    for ok in ("oi", "Olá!", "bom dia", "hi", "Thanks!", "hola", "buenos días", "gracias"):
        assert is_fusion_trivial_greeting(ok, [{"role": "user", "content": ok}]) is True

    for nope in (
        "continue",
        "e o prazo?",
        "oi, revise o anexo",
        "obrigado, mas qual o erro 404?",
        "oi 123",
    ):
        assert is_fusion_trivial_greeting(nope, [{"role": "user", "content": nope}]) is False

    # Segundo turno ou memória/projeto/anexo -> sempre False
    assert is_fusion_trivial_greeting(
        "oi",
        [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}, {"role": "user", "content": "oi"}],
    ) is False
    assert is_fusion_trivial_greeting("oi", [{"role": "user", "content": "oi"}], active_project_id="proj-1") is False
    assert is_fusion_trivial_greeting("oi", [{"role": "user", "content": "oi"}], memory_used=True) is False
    assert is_fusion_trivial_greeting("oi", [{"role": "user", "content": "oi"}], attachment_ids=["att-1"]) is False


@pytest.mark.asyncio
async def test_f09_default_keeps_full_panel_and_experimental_opt_in_runs_judge_only(tmp_path, monkeypatch):
    """Modo padrão mantém N proponentes + Juiz; opção experimental usa só 1 geração do Juiz sem inventar proponentes."""
    db_path = tmp_path / "f09_trivial.db"
    monkeypatch.setattr(db_mod, "DB_PATH", db_path)
    conv_id = await _seed_f09_db(db_path)

    assert orch_mod.FUSION_TRIVIAL_SHORTCUT_ENABLED is False

    class Prov:
        def __init__(self, pid: str):
            self.pid = pid
            self.api_key = "k"

        async def stream_chat(self, **kwargs):
            yield f"Olá de {self.pid}"

    async def fake_get_provider(pid, conn, user_id=None):
        return Prov(pid)

    class NullWS:
        async def send_json(self, payload):
            pass

    # 1. Padrão: saudação roda painel completo (2 proposers + 1 judge = 3 despachos) e marca sombra
    with capture_fusion_metrics() as cap_def, \
         patch("backend.fusion.orchestrator.get_provider", side_effect=fake_get_provider), \
         patch("backend.fusion.orchestrator._precisa_refinar", return_value=False):
        res_def = await executar_fusion(
            "Olá!",
            [{"role": "user", "content": "Olá!"}],
            NullWS(),
            conv_id,
            user_id="u-f09",
            turn_id="t-def",
        )
    assert res_def.outcome == "success"
    assert cap_def[0].logical_dispatch_count() == 3
    assert cap_def[0].shortcut_used == "shadow:trivial_greeting"

    # 2. Experimental habilitado: saudação usa 1 despacho do Juiz e positions=[]
    monkeypatch.setattr(orch_mod, "FUSION_TRIVIAL_SHORTCUT_ENABLED", True)
    with capture_fusion_metrics() as cap_exp, \
         patch("backend.fusion.orchestrator.get_provider", side_effect=fake_get_provider), \
         patch("backend.fusion.orchestrator._precisa_refinar", return_value=False):
        res_exp = await executar_fusion(
            "Olá!",
            [{"role": "user", "content": "Olá!"}],
            NullWS(),
            conv_id,
            user_id="u-f09",
            turn_id="t-exp",
        )
    assert res_exp.outcome == "success"
    assert res_exp.reason == "trivial_greeting_shortcut"
    assert res_exp.positions == []
    assert cap_exp[0].logical_dispatch_count() == 1
    assert cap_exp[0].shortcut_used == "trivial_greeting_judge_only"

    # Contraexemplo no modo experimental continua usando o painel completo
    with capture_fusion_metrics() as cap_ce, \
         patch("backend.fusion.orchestrator.get_provider", side_effect=fake_get_provider), \
         patch("backend.fusion.orchestrator._precisa_refinar", return_value=False):
        res_ce = await executar_fusion(
            "e o prazo?",
            [{"role": "user", "content": "e o prazo?"}],
            NullWS(),
            conv_id,
            user_id="u-f09",
            turn_id="t-ce",
        )
    assert res_ce.reason == "completed"
    assert cap_ce[0].logical_dispatch_count() == 3
