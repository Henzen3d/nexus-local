"""Testes de admissão, cota do Juiz, exclusividade de provedores e 429 no Fusion (F-04)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import uuid
from unittest.mock import patch

import aiosqlite
import pytest

from backend import database as db_mod
from backend.fusion.metrics import capture_fusion_metrics
from backend.fusion.orchestrator import executar_fusion
from backend.providers.base import ProviderHTTPError, RateLimitError
from backend.ranking.admission import admission_controller
from backend.ranking.health_registry import health_registry
from backend.ranking.quota import is_credential_quarantined
from backend.ranking.token_bucket import token_bucket_manager


async def _seed_f04_db(db_path) -> dict[str, str]:
    await db_mod.init_db()
    conv_id = str(uuid.uuid4())
    user_id = "u-f04-a"
    user_b = "u-f04-b"
    async with aiosqlite.connect(db_path) as db:
        await db.execute("UPDATE providers SET enabled = 0")
        await db.execute("UPDATE models SET enabled = 0")
        await db.execute("INSERT OR REPLACE INTO users(id, username, password_hash) VALUES (?, 'f04a', 'h')", (user_id,))
        await db.execute("INSERT OR REPLACE INTO users(id, username, password_hash) VALUES (?, 'f04b', 'h')", (user_b,))
        await db.executemany(
            "INSERT OR REPLACE INTO providers(id, name, base_url, is_free, enabled, api_key) VALUES (?, ?, 'https://example.invalid', 1, 1, ?)",
            [
                ("p1", "P1", "key-a-p1"),
                ("p2", "P2", "key-a-p2"),
                ("p3", "P3", "key-a-p3"),
                ("p_res1", "PRes1", "key-a-res1"),
                ("p_res2", "PRes2", "key-a-res2"),
                ("groq", "Groq", "key-a-groq"),
            ],
        )
        await db.executemany(
            "INSERT OR REPLACE INTO user_api_keys(user_id, provider_id, api_key) VALUES (?, ?, ?)",
            [
                (user_id, "p1", "key-a-p1"),
                (user_id, "p2", "key-a-p2"),
                (user_id, "p3", "key-a-p3"),
                (user_id, "p_res1", "key-a-res1"),
                (user_id, "p_res2", "key-a-res2"),
                (user_id, "groq", "key-a-groq"),
                (user_b, "p1", "key-b-p1"),
                (user_b, "p2", "key-b-p2"),
                (user_b, "p3", "key-b-p3"),
                (user_b, "groq", "key-b-groq"),
            ],
        )
        await db.executemany(
            "INSERT OR REPLACE INTO models(id, provider_id, name, display_name, context_length, confirmed_free, enabled) VALUES (?, ?, ?, ?, 131072, 1, 1)",
            [
                ("p1/m1", "p1", "m1", "M1"),
                ("p2/m2", "p2", "m2", "M2"),
                ("p3/m3", "p3", "m3", "M3"),
                ("p_res1/m_r1", "p_res1", "m_r1", "Res1"),
                ("p_res2/m_r2", "p_res2", "m_r2", "Res2"),
                ("groq/judge", "groq", "judge", "Judge"),
            ],
        )
        await db.executemany(
            "INSERT OR REPLACE INTO model_rankings(model_id, nexuslocal_score) VALUES (?, ?)",
            [
                ("p1/m1", 80),
                ("p2/m2", 80),
                ("p3/m3", 80),
                ("p_res1/m_r1", 98),
                ("p_res2/m_r2", 92),
                ("groq/judge", 70),
            ],
        )
        await db.execute(
            "INSERT OR REPLACE INTO conversations(id, user_id, title, model_id, provider_id) VALUES (?, ?, 'F04', 'groq/judge', 'groq')",
            (conv_id, user_id),
        )
        await db.execute(
            "INSERT OR REPLACE INTO fusion_config(id, judge_provider_id, judge_model_id, enabled, grounding_enabled) VALUES (1, 'groq', 'groq/judge', 1, 0)"
        )
        await db.execute("DELETE FROM fusion_models")
        await db.execute(
            "INSERT INTO fusion_models(provider_id, model_id, position) VALUES "
            "('p1', 'p1/m1', 0), ('p2', 'p2/m2', 1), ('p3', 'p3/m3', 2)"
        )
        await db.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('failover_enabled', 'true')")
        await db.commit()
    return {"user_id": user_id, "user_b": user_b, "conv_id": conv_id}


@pytest.fixture(autouse=True)
def _cleanup_singletons():
    _reset()
    yield
    _reset()


def _reset():
    token_bucket_manager.reset()
    admission_controller.reset()
    health_registry._records.clear()


@pytest.mark.asyncio
async def test_f04_concurrent_fallbacks_never_collide_on_same_provider(tmp_path, monkeypatch):
    """Dois fallbacks sincronizados por asyncio.Event nunca despacham para o mesmo provedor efetivo."""
    _reset()
    db_path = tmp_path / "f04_collision.db"
    monkeypatch.setattr(db_mod, "DB_PATH", db_path)
    seed = await _seed_f04_db(db_path)

    fail_sync = asyncio.Event()
    fail_count = 0

    class CollidingProv:
        def __init__(self, pid: str):
            self.pid = pid
            self.api_key = f"key-a-{pid}"

        async def stream_chat(self, **kwargs):
            nonlocal fail_count
            if self.pid in ("p1", "p2"):
                fail_count += 1
                if fail_count == 2:
                    fail_sync.set()
                await fail_sync.wait()
                raise RateLimitError(retry_after=30, provider=self.pid)
            yield f"Resposta de {self.pid}"

    async def fake_get_provider(pid, conn, user_id=None):
        return CollidingProv(pid)

    class NullWS:
        async def send_json(self, payload):
            pass

    with capture_fusion_metrics() as captured, \
         patch("backend.fusion.orchestrator.get_provider", side_effect=fake_get_provider), \
         patch("backend.fusion.orchestrator._precisa_refinar", return_value=False):
        res = await executar_fusion(
            prompt="Teste colisão",
            history=[{"role": "user", "content": "Teste colisão"}],
            websocket=NullWS(),
            conversation_id=seed["conv_id"],
            user_id=seed["user_id"],
            turn_id="t-f04-col",
        )

    assert res.outcome == "success"
    done_providers = [p["provider_id"] for p in res.positions if p["status"] == "done"]
    # Todos os provedores efetivos no painel devem ser distintos (p1->p_res1, p2->p_res2 ou vice-versa, p3->p3)
    assert len(done_providers) == len(set(done_providers)), f"Colisão detectada: {done_providers}"
    assert set(done_providers) == {"p_res1", "p_res2", "p3"}
    assert captured[0].terminal_count == 1
    for pid, mid in [("p_res1", "p_res1/m_r1"), ("p_res2", "p_res2/m_r2"), ("p3", "p3/m3"), ("groq", "groq/judge")]:
        assert admission_controller.get_in_flight_counts(mid, pid) == (0, 0)


@pytest.mark.asyncio
async def test_f04_ineligible_judge_aborts_before_proposers_with_zero_dispatches(tmp_path, monkeypatch):
    """Juiz inelegível no início implica zero despachos aos proponentes."""
    _reset()
    db_path = tmp_path / "f04_judge_inelig.db"
    monkeypatch.setattr(db_mod, "DB_PATH", db_path)
    seed = await _seed_f04_db(db_path)

    reset_at = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
    async with aiosqlite.connect(db_path) as db:
        await db.execute(
            "INSERT OR REPLACE INTO model_quota_status(model_id, status, estimated_reset_at) "
            "VALUES ('groq/judge', 'exhausted', ?)",
            (reset_at,),
        )
        await db.commit()

    dispatches = 0

    class NeverCalledProv:
        api_key = "k"

        async def stream_chat(self, **kwargs):
            nonlocal dispatches
            dispatches += 1
            yield "never"

    async def fake_get_provider(pid, conn, user_id=None):
        return NeverCalledProv()

    sent = []

    class FakeWS:
        async def send_json(self, payload):
            sent.append(payload)

    with patch("backend.fusion.orchestrator.get_provider", side_effect=fake_get_provider):
        res = await executar_fusion(
            prompt="Teste juiz esgotado",
            history=[{"role": "user", "content": "Teste juiz esgotado"}],
            websocket=FakeWS(),
            conversation_id=seed["conv_id"],
            user_id=seed["user_id"],
            turn_id="t-f04-ji",
        )

    assert dispatches == 0
    assert res.outcome == "error"
    assert res.reason.startswith("judge_unavailable:")
    term = [m for m in sent if m.get("type") == "stream_end"]
    assert len(term) == 1


@pytest.mark.asyncio
async def test_f04_429_before_and_after_first_chunk_and_refine_detector_penalties(tmp_path, monkeypatch):
    """429 pré-stream faz no máximo 1 retry elegível; 429 pós-trecho não faz retry; 429 em auxiliar penaliza Juiz."""
    _reset()
    db_path = tmp_path / "f04_429.db"
    monkeypatch.setattr(db_mod, "DB_PATH", db_path)
    seed = await _seed_f04_db(db_path)

    # 1. p1 falha 429 pré-stream (faz failover para p_res1); p2 falha 429 pós-primeiro-trecho (0 retries!)
    p2_calls = 0

    class RateLimitProv:
        def __init__(self, pid: str):
            self.pid = pid
            self.api_key = f"key-a-{pid}"

        async def stream_chat(self, **kwargs):
            nonlocal p2_calls
            if self.pid == "p1":
                raise RateLimitError(retry_after=45, provider="p1")
            if self.pid == "p2":
                p2_calls += 1
                yield "Trecho parcial antes de 429 "
                raise RateLimitError(retry_after=25, provider="p2")
            yield f"Ok {self.pid}"

    async def fake_get_provider(pid, conn, user_id=None):
        return RateLimitProv(pid)

    class NullWS:
        async def send_json(self, payload):
            pass

    with capture_fusion_metrics() as captured, \
         patch("backend.fusion.orchestrator.get_provider", side_effect=fake_get_provider), \
         patch("backend.fusion.orchestrator._precisa_refinar", return_value=False):
        res = await executar_fusion(
            prompt="Teste 429",
            history=[{"role": "user", "content": "Teste 429"}],
            websocket=NullWS(),
            conversation_id=seed["conv_id"],
            user_id=seed["user_id"],
            turn_id="t-f04-429",
        )

    assert p2_calls == 1  # Sem retry após primeiro trecho!
    assert res.outcome == "success"
    p1_pos = next(p for p in res.positions if p["model_id"] == "p1/m1")
    assert p1_pos["status"] == "done" and p1_pos["was_fallback"] is True
    p2_pos = next(p for p in res.positions if p["model_id"] == "p2/m2")
    assert p2_pos["status"] == "error" and p2_pos["error_reason"] == "rate_limit"

    # record_request incrementado para sucessos (p_res1, p3, groq/judge)
    async with aiosqlite.connect(db_path) as db:
        async with db.execute("SELECT status, current_day_count FROM model_quota_status WHERE model_id = 'p1/m1'") as cur:
            row_p1 = await cur.fetchone()
            assert row_p1[0] == "exhausted"
        async with db.execute("SELECT current_day_count FROM model_quota_status WHERE model_id = 'groq/judge'") as cur:
            row_j = await cur.fetchone()
            assert row_j[0] >= 1

    # 2. Erro 403 no detector de claims aplica quarentena na credencial do Juiz e sinaliza indisponibilidade
    _reset()
    async with aiosqlite.connect(db_path) as db:
        await db.execute("DELETE FROM model_quota_status")
        await db.execute("UPDATE fusion_config SET grounding_enabled = 1 WHERE id = 1")
        await db.execute("INSERT OR REPLACE INTO web_search_config(id, enabled, heuristic_enabled) VALUES (1, 1, 0)")
        await db.commit()

    judge_prompts = []

    class AuthFailDetectorProv:
        def __init__(self, pid: str):
            self.pid = pid
            self.api_key = f"key-a-{pid}"

        async def stream_chat(self, messages, **kwargs):
            txt = str(messages)
            if "afirmações factuais VERIFICÁVEIS" in txt:
                raise ProviderHTTPError(403, "403 invalid key", provider="groq")
            if self.pid == "groq":
                judge_prompts.append(txt)
                yield "Síntese com aviso"
                return
            yield f"Ok {self.pid}"

    async def fake_get_403(pid, conn, user_id=None):
        return AuthFailDetectorProv(pid)

    with patch("backend.fusion.orchestrator.get_provider", side_effect=fake_get_403), \
         patch("backend.fusion.orchestrator._precisa_refinar", return_value=False):
        res2 = await executar_fusion(
            prompt="Teste 403 detector",
            history=[{"role": "user", "content": "Teste 403 detector"}],
            websocket=NullWS(),
            conversation_id=seed["conv_id"],
            user_id=seed["user_id"],
            force_grounding=True,
            turn_id="t-f04-403",
        )

    # Credencial do usuário A para groq entrou em quarentena; usuário B com outra chave não!
    async with aiosqlite.connect(db_path) as db:
        assert await is_credential_quarantined("groq", "key-a-groq", db) is True
        assert await is_credential_quarantined("groq", "key-b-groq", db) is False
    # Síntese não pôde rodar porque detector colocou groq em quarentena -> aborta no recheck antes da síntese!
    assert res2.outcome == "error"
    assert "judge_unavailable" in res2.reason


@pytest.mark.asyncio
async def test_f04_judge_margin_reserved_and_local_refusal_does_not_harm_health(tmp_path, monkeypatch):
    """Auxiliar/proponente no mesmo provedor do Juiz preserva margem para a síntese; recusa local não penaliza saúde."""
    _reset()
    db_path = tmp_path / "f04_margin.db"
    monkeypatch.setattr(db_mod, "DB_PATH", db_path)
    seed = await _seed_f04_db(db_path)

    # Coloca groq com apenas 1 token no bucket (o suficiente para o Juiz, mas não para refino + Juiz)
    groq_bucket = token_bucket_manager._buckets["groq"]
    groq_bucket.tokens = 1.0

    calls_by_role = []

    class MarginProv:
        def __init__(self, pid: str):
            self.pid = pid
            self.api_key = f"key-a-{pid}"

        async def stream_chat(self, messages, **kwargs):
            calls_by_role.append((self.pid, str(messages)[:60]))
            yield f"Ok {self.pid}"

    async def fake_get_margin(pid, conn, user_id=None):
        return MarginProv(pid)

    class NullWS:
        async def send_json(self, payload):
            pass

    with capture_fusion_metrics() as captured, \
         patch("backend.fusion.orchestrator.get_provider", side_effect=fake_get_margin), \
         patch("backend.fusion.orchestrator._precisa_refinar", return_value=True):
        res = await executar_fusion(
            prompt="E quanto a isso?",
            history=[
                {"role": "user", "content": "Contexto"},
                {"role": "assistant", "content": "Resposta"},
                {"role": "user", "content": "E quanto a isso?"},
            ],
            websocket=NullWS(),
            conversation_id=seed["conv_id"],
            user_id=seed["user_id"],
            turn_id="t-f04-margin",
        )

    # Refino foi recusado localmente (judge_quota_reserved), mas o Juiz conseguiu sintetizar!
    assert res.outcome == "success"
    refine_attempts = [a for a in captured[0].attempts if a.role == "refine"]
    assert len(refine_attempts) == 1
    assert refine_attempts[0].outcome == "rejected_local"
    assert refine_attempts[0].reason == "judge_quota_reserved"
    # Saúde do modelo do Juiz não foi penalizada pela recusa local
    rec = health_registry.get_record("groq/judge")
    assert rec is None or (rec.penalty_p == 0.0 and rec.last_failure_time == 0.0)
