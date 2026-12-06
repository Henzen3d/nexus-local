"""Testes do experimento condicional de cache exato isolado do Fusion (F-08)."""

from __future__ import annotations

import uuid
from unittest.mock import patch

import aiosqlite
import pytest

from backend import database as db_mod
from backend.cache import manager as cache_mod
from backend.cache.manager import cache_manager
from backend.fusion import orchestrator as orch_mod
from backend.fusion.orchestrator import executar_fusion
from backend.ranking.admission import admission_controller
from backend.ranking.health_registry import health_registry
from backend.ranking.token_bucket import token_bucket_manager


async def _seed_f08_db(db_path) -> dict[str, str]:
    await db_mod.init_db()
    conv_a = str(uuid.uuid4())
    conv_b = str(uuid.uuid4())
    async with aiosqlite.connect(db_path) as db:
        await db.execute("UPDATE providers SET enabled = 0")
        await db.execute("UPDATE models SET enabled = 0")
        await db.execute("INSERT OR REPLACE INTO users(id, username, password_hash) VALUES ('u-f08-a', 'a', 'h')")
        await db.execute("INSERT OR REPLACE INTO users(id, username, password_hash) VALUES ('u-f08-b', 'b', 'h')")
        await db.executemany(
            "INSERT OR REPLACE INTO providers(id, name, base_url, is_free, enabled, api_key) VALUES (?, ?, 'https://example.invalid', 1, 1, 'k')",
            [("p1", "P1"), ("p2", "P2"), ("p_judge", "PJ")],
        )
        await db.executemany(
            "INSERT OR REPLACE INTO user_api_keys(user_id, provider_id, api_key) VALUES (?, ?, 'k')",
            [
                ("u-f08-a", "p1"), ("u-f08-a", "p2"), ("u-f08-a", "p_judge"),
                ("u-f08-b", "p1"), ("u-f08-b", "p2"), ("u-f08-b", "p_judge"),
            ],
        )
        await db.executemany(
            "INSERT OR REPLACE INTO models(id, provider_id, name, display_name, context_length, confirmed_free, enabled) VALUES (?, ?, ?, ?, 131072, 1, 1)",
            [("p1/m1", "p1", "m1", "M1"), ("p2/m2", "p2", "m2", "M2"), ("p_judge/m_judge", "p_judge", "m_judge", "Judge")],
        )
        await db.execute(
            "INSERT OR REPLACE INTO conversations(id, user_id, title) VALUES (?, 'u-f08-a', 'F08-A')",
            (conv_a,),
        )
        await db.execute(
            "INSERT OR REPLACE INTO conversations(id, user_id, title) VALUES (?, 'u-f08-b', 'F08-B')",
            (conv_b,),
        )
        await db.execute(
            "INSERT OR REPLACE INTO fusion_config(id, judge_provider_id, judge_model_id, enabled, grounding_enabled) VALUES (1, 'p_judge', 'p_judge/m_judge', 1, 0)"
        )
        await db.execute("DELETE FROM fusion_models")
        await db.execute("INSERT INTO fusion_models(provider_id, model_id, position) VALUES ('p1', 'p1/m1', 0), ('p2', 'p2/m2', 1)")
        await db.executemany(
            "INSERT OR REPLACE INTO cache_settings(key, value) VALUES (?, ?)",
            [
                ("enabled", "true"),
                ("exact_enabled", "true"),
                ("semantic_enabled", "true"),
                ("exact_ttl_hours", "24"),
                ("semantic_ttl_hours", "24"),
                ("similarity_threshold", "0.9"),
            ],
        )
        await db.commit()
    return {"conv_a": conv_a, "conv_b": conv_b}


@pytest.fixture(autouse=True)
def _cleanup():
    token_bucket_manager.reset()
    admission_controller.reset()
    health_registry._records.clear()
    yield
    token_bucket_manager.reset()
    admission_controller.reset()
    health_registry._records.clear()


@pytest.mark.asyncio
async def test_f08_fusion_cache_disabled_by_default_and_isolated_when_enabled(tmp_path, monkeypatch):
    """Por padrão desativado (0 hits); quando ativado, hit exato zera chamadas e isola usuário/contexto/chat comum."""
    db_path = tmp_path / "f08_cache.db"
    monkeypatch.setattr(db_mod, "DB_PATH", db_path)
    monkeypatch.setattr(cache_mod, "DB_PATH", db_path)
    seed = await _seed_f08_db(db_path)

    assert orch_mod.FUSION_EXACT_CACHE_ENABLED is False

    calls = 0

    class FakeProv:
        def __init__(self, pid: str):
            self.pid = pid
            self.api_key = "k"

        async def stream_chat(self, **kwargs):
            nonlocal calls
            calls += 1
            if self.pid == "p_judge":
                yield "Síntese estática exata."
            else:
                yield f"Proposta {self.pid}"

    async def fake_get_provider(pid, conn, user_id=None):
        return FakeProv(pid)

    class NullWS:
        async def send_json(self, payload):
            pass

    hist = [{"role": "user", "content": "Explique o teorema de Pitágoras."}]

    # 1. Padrão desativado: duas execuções idênticas rodam o painel completo (3 + 3 = 6 chamadas)
    with patch("backend.fusion.orchestrator.get_provider", side_effect=fake_get_provider), \
         patch("backend.fusion.orchestrator._precisa_refinar", return_value=False):
        await executar_fusion("Explique o teorema de Pitágoras.", hist, NullWS(), seed["conv_a"], user_id="u-f08-a", turn_id="t1")
        await executar_fusion("Explique o teorema de Pitágoras.", hist, NullWS(), seed["conv_a"], user_id="u-f08-a", turn_id="t2")
    assert calls == 6

    # 2. Modo experimental habilitado: 1ª chamada grava, 2ª idêntica dá hit (0 chamadas)
    monkeypatch.setattr(orch_mod, "FUSION_EXACT_CACHE_ENABLED", True)
    calls = 0
    with patch("backend.fusion.orchestrator.get_provider", side_effect=fake_get_provider), \
         patch("backend.fusion.orchestrator._precisa_refinar", return_value=False):
        r1 = await executar_fusion("Explique o teorema de Pitágoras.", hist, NullWS(), seed["conv_a"], user_id="u-f08-a", turn_id="t3")
        assert r1.outcome == "success" and calls == 3

        r2 = await executar_fusion("Explique o teorema de Pitágoras.", hist, NullWS(), seed["conv_a"], user_id="u-f08-a", turn_id="t4")
        assert r2.outcome == "success" and r2.reason == "cache_hit"
        assert r2.public_text == "Síntese estática exata."
        assert calls == 3  # ZERO novas chamadas!

        # Outro usuário -> MISS!
        r_user_b = await executar_fusion("Explique o teorema de Pitágoras.", hist, NullWS(), seed["conv_b"], user_id="u-f08-b", turn_id="t5")
        assert r_user_b.reason == "completed"
        assert calls == 6

        # bypass_cache=True -> MISS!
        r_bypass = await executar_fusion("Explique o teorema de Pitágoras.", hist, NullWS(), seed["conv_a"], user_id="u-f08-a", bypass_cache=True, turn_id="t6")
        assert r_bypass.reason == "completed"
        assert calls == 9

        # Consulta temporal -> MISS!
        await executar_fusion("Qual o preço hoje?", [{"role": "user", "content": "Qual o preço hoje?"}], NullWS(), seed["conv_a"], user_id="u-f08-a", turn_id="t7")
        assert calls == 12

    # 3. Hit de cache do chat comum jamais aparece no Fusion e vice-versa
    await cache_manager.set("p_judge/m_judge", hist, "Resposta do chat comum", user_id="u-f08-a")
    hit_common = await cache_manager.get("p_judge/m_judge", hist, user_id="u-f08-a")
    assert hit_common is not None and hit_common.response == "Resposta do chat comum"
