"""Testes automatizados para os novos provedores gratuitos: OrcaRouter, Bynara e InkStone."""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import uuid
from pathlib import Path
import pytest

os.environ.setdefault("JWT_SECRET", "test-free-providers-secret")
os.environ.setdefault("ORCAROUTER_API_KEY", "sk-orca-test-key")
os.environ.setdefault("BYNARA_API_KEY", "sk-bynara-test-key")
os.environ.setdefault("INKSTONE_API_KEY", "sk-inkstone-test-key")

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture
async def fresh_db():
    from backend import database as dbmod

    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    dbmod.DB_PATH = Path(path)
    await dbmod.init_db()
    yield dbmod
    try:
        if Path(path).exists():
            Path(path).unlink(missing_ok=True)
    except Exception:
        pass


@pytest.mark.asyncio
async def test_orcarouter_and_bynara_registration(fresh_db):
    """Verifica que OrcaRouter e Bynara foram cadastrados como gratuitos com seus modelos confirmados."""
    db = await fresh_db.get_db()
    try:
        # 1. Provedores
        async with db.execute(
            "SELECT id, name, base_url, is_free FROM providers WHERE id IN ('orcarouter', 'bynara')"
        ) as cur:
            providers = {row[0]: row for row in await cur.fetchall()}

        assert "orcarouter" in providers
        assert providers["orcarouter"][1] == "OrcaRouter"
        assert providers["orcarouter"][2] == "https://api.orcarouter.ai/v1"
        assert providers["orcarouter"][3] == 1  # is_free

        assert "bynara" in providers
        assert providers["bynara"][1] == "Bynara"
        assert providers["bynara"][2] == "https://router.bynara.id/v1"
        assert providers["bynara"][3] == 1  # is_free

        # 2. Modelos OrcaRouter
        async with db.execute(
            "SELECT id, name, display_name, confirmed_free FROM models WHERE provider_id = 'orcarouter'"
        ) as cur:
            orca_models = {row[1]: row for row in await cur.fetchall()}

        expected_orca = [
            "orcarouter/free",
            "tencent/hy4-preview-free",
            "tencent/hy3-free",
            "z-ai/glm-5.3-flash-free",
            "deepseek/deepseek-v4-flash-free",
        ]
        for m in expected_orca:
            assert m in orca_models, f"Modelo {m} não encontrado em OrcaRouter"
            assert orca_models[m][3] == 1, f"Modelo {m} deve estar confirmado_free == 1"

        # 3. Modelos Bynara
        async with db.execute(
            "SELECT id, name, display_name, confirmed_free FROM models WHERE provider_id = 'bynara'"
        ) as cur:
            bynara_models = {row[1]: row for row in await cur.fetchall()}

        expected_bynara = [
            "agnes-2.5-flash",
            "laguna-s-2.1",
            "nemotron-3-ultra-free",
            "nemotron-3.5-lightning-free",
        ]
        for m in expected_bynara:
            assert m in bynara_models, f"Modelo {m} não encontrado em Bynara"
            assert bynara_models[m][3] == 1, f"Modelo {m} deve estar confirmado_free == 1"

    finally:
        await db.close()


@pytest.mark.asyncio
async def test_inkstone_registration(fresh_db):
    """Verifica que InkStone foi cadastrado como gratuito com os 10 modelos confirmados."""
    db = await fresh_db.get_db()
    try:
        # 1. Provedor InkStone
        async with db.execute(
            "SELECT id, name, base_url, is_free FROM providers WHERE id = 'inkstone'"
        ) as cur:
            prov = await cur.fetchone()
        assert prov is not None
        assert prov[0] == "inkstone"
        assert prov[1] == "InkStone"
        assert prov[2] == "https://discovery-api.intern-ai.org.cn/v1"
        assert prov[3] == 1  # is_free

        # 2. Modelos do InkStone com confirmed_free = 1 e supports_vision coerente
        async with db.execute(
            "SELECT id, name, display_name, confirmed_free, context_length, supports_vision FROM models WHERE provider_id = 'inkstone'"
        ) as cur:
            models = {row[1]: row for row in await cur.fetchall()}

        expected_inkstone = {
            "Agents-A1": 1,
            "Atria-Dawn": 0,
            "deepseek-v4.1-flash-1017": 1,
            "glm-5.3": 0,
            "intern-s2": 1,
            "kimi-k3.1-pro": 1,
            "qwen3.8-27b": 1,
            "Sage-A1.5": 1,
            "Sage-A1.5-Taiyi": 0,
            "Sage-S2.1-Flash": 1,
        }
        assert len(models) == 10, f"Esperado 10 modelos para inkstone, encontrado {len(models)}"
        for m, exp_vision in expected_inkstone.items():
            assert m in models, f"Modelo {m} não encontrado em InkStone"
            assert models[m][3] == 1, f"Modelo {m} deve estar confirmado_free == 1"
            assert models[m][5] == exp_vision, f"Modelo {m} deve ter supports_vision == {exp_vision}"

        # 3. Nenhum resquício legado de atria no db (mesmo após inserir registro antigo)
        await db.execute(
            "INSERT OR REPLACE INTO providers (id, name, base_url, api_key, enabled, is_free) VALUES ('custom:atria', 'Atria', 'https://old.invalid/v1', '', 1, 1)"
        )
        await db.execute(
            "INSERT OR REPLACE INTO models (id, provider_id, name, display_name, context_length, enabled, confirmed_free) VALUES ('custom:atria/Atria-Dawn-Preview', 'custom:atria', 'Atria-Dawn-Preview', 'Atria Dawn Preview', 131072, 1, 1)"
        )
        await db.commit()
    finally:
        await db.close()

    await fresh_db.init_db()

    db = await fresh_db.get_db()
    try:
        async with db.execute(
            "SELECT COUNT(*) FROM providers WHERE id IN ('atria', 'custom:atria', 'custom:custom:atria')"
        ) as cur:
            assert (await cur.fetchone())[0] == 0
        async with db.execute(
            "SELECT COUNT(*) FROM models WHERE LOWER(name) = 'atria-dawn-preview' OR provider_id IN ('atria', 'custom:atria', 'custom:custom:atria')"
        ) as cur:
            assert (await cur.fetchone())[0] == 0
    finally:
        await db.close()


def test_inkstone_input_modalities_vision_detection():
    from backend.providers.model_fetcher import _model_supports_vision

    assert _model_supports_vision({"input_modalities": [{"type": "text"}, {"type": "image"}]}) is True
    assert _model_supports_vision({"input_modalities": [{"type": "text"}]}) is False
    assert _model_supports_vision({"input_modalities": ["text", "image"]}) is True
    assert _model_supports_vision({}) is False


@pytest.mark.asyncio
async def test_provider_resolution_fallback(fresh_db, monkeypatch):
    """Verifica que chamadas sem chave pessoal usam a chave compartilhada de env."""
    monkeypatch.setenv("ORCAROUTER_API_KEY", "sk-orca-test-key")
    monkeypatch.setenv("BYNARA_API_KEY", "sk-bynara-test-key")
    monkeypatch.setenv("INKSTONE_API_KEY", "sk-inkstone-test-key")
    from backend.providers.registry import get_provider

    db = await fresh_db.get_db()
    try:
        user_id = str(uuid.uuid4())
        await db.execute(
            "INSERT INTO users (id, username, password_hash, role) VALUES (?, 'tester', 'x', 'user')",
            (user_id,),
        )
        await db.commit()

        # Usuário sem chave pessoal obtém provider com a chave configurada no env
        orca = await get_provider("orcarouter", db, user_id=user_id)
        assert orca.api_key == "sk-orca-test-key"
        assert orca.base_url == "https://api.orcarouter.ai/v1"

        bynara = await get_provider("bynara", db, user_id=user_id)
        assert bynara.api_key == "sk-bynara-test-key"
        assert bynara.base_url == "https://router.bynara.id/v1"

        # Provedor gratuito InkStone (chave de env compartilhada)
        inkstone = await get_provider("inkstone", db, user_id=user_id)
        assert inkstone.api_key == "sk-inkstone-test-key"
        assert inkstone.base_url == "https://discovery-api.intern-ai.org.cn/v1"

    finally:
        await db.close()
