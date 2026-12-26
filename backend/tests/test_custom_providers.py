import uuid
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.auth import create_access_token
from backend.database import get_db, init_db
from backend.providers.base import OpenAICompatProvider
from backend.providers.registry import get_provider
from backend.ranking.eligibility import check_candidate_eligibility
from backend.ranking.scorer import build_ranking_overview
from backend.ranking.smart_router import invalidate_model_cache, load_routing_catalog
from backend.routers.account import router as account_router
from backend.routers.admin import router as admin_router


def _build_app() -> TestClient:
    app = FastAPI()
    app.include_router(admin_router)
    app.include_router(account_router)
    return TestClient(app)


async def _seed_users():
    await init_db()
    db = await get_db()
    try:
        user_a = str(uuid.uuid4())
        user_b = str(uuid.uuid4())
        admin_u = str(uuid.uuid4())
        suffix = uuid.uuid4().hex[:6]
        await db.execute(
            "INSERT INTO users (id, username, password_hash, role) VALUES (?, ?, 'x', 'user')",
            (user_a, f"alice_{suffix}"),
        )
        await db.execute(
            "INSERT INTO users (id, username, password_hash, role) VALUES (?, ?, 'x', 'user')",
            (user_b, f"bob_{suffix}"),
        )
        await db.execute(
            "INSERT INTO users (id, username, password_hash, role) VALUES (?, ?, 'x', 'admin')",
            (admin_u, f"root_{suffix}"),
        )
        await db.commit()
        return (
            user_a,
            create_access_token(user_a, f"alice_{suffix}", "user"),
            user_b,
            create_access_token(user_b, f"bob_{suffix}", "user"),
            admin_u,
            create_access_token(admin_u, f"root_{suffix}", "admin"),
        )
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_custom_provider_lifecycle_and_strict_isolation():
    user_a, tok_a, user_b, tok_b, _admin_id, tok_admin = await _seed_users()
    client = _build_app()
    hdr_a = {"Authorization": f"Bearer {tok_a}"}
    hdr_b = {"Authorization": f"Bearer {tok_b}"}
    hdr_admin = {"Authorization": f"Bearer {tok_admin}"}

    fake_models = [
        {
            "model_name": "qwen/qwen4-35b-a3b-uncensored",
            "context_length": 1048576,
            "supports_vision": False,
        }
    ]
    raw_secret = "fake-a"
    base_url = "https://api.inferway.example/v1"

    with (
        patch("backend.providers.custom.is_safe_public_url", new=AsyncMock(return_value=True)),
        patch(
            "backend.providers.model_fetcher.ModelFetcher.fetch_generic",
            new=AsyncMock(return_value=fake_models),
        ),
    ):
        res = client.post(
            "/api/admin/providers",
            headers=hdr_a,
            json={
                "name": "Inferway",
                "base_url": base_url + "/",
                "api_key": raw_secret,
                "is_free": False,
            },
        )
        assert res.status_code == 201, res.text
        payload = res.json()
        assert payload["ok"] is True
        assert raw_secret not in res.text
        prov = payload["provider"]
        pid = prov["id"]
        mid = f"{pid}/qwen/qwen4-35b-a3b-uncensored"
        assert prov["is_custom"] is True
        assert prov["base_url"] == base_url
        assert prov["has_key"] is True
        assert prov["models_count"] == 1

        # Duplicate normalized base_url for same user -> 409
        dup = client.post(
            "/api/admin/providers",
            headers=hdr_a,
            json={
                "name": "Inferway Copy",
                "base_url": base_url,
                "api_key": "fake-b",
            },
        )
        assert dup.status_code == 409

        # User A sees provider and model enabled
        provs_a = client.get("/api/admin/providers", headers=hdr_a).json()
        prov_a = next((p for p in provs_a if p["id"] == pid), None)
        assert prov_a is not None
        assert prov_a["is_custom"] is True
        assert raw_secret not in str(prov_a)
        assert any(m["id"] == mid and m["enabled"] is True for m in prov_a["models"])

        models_a = client.get("/api/admin/models", headers=hdr_a).json()
        model_a = next((m for m in models_a if m["id"] == mid), None)
        assert model_a is not None
        assert model_a["context_length"] == 1048576

        # User B and Admin cannot see User A's private provider or models
        for other_hdr in (hdr_b, hdr_admin):
            other_provs = client.get("/api/admin/providers", headers=other_hdr).json()
            assert all(p["id"] != pid for p in other_provs)
            other_models = client.get("/api/admin/models", headers=other_hdr).json()
            assert all(m["id"] != mid for m in other_models)

        # User B gets 404 on every mutating endpoint (including account key route)
        assert client.patch(f"/api/admin/providers/{pid}", headers=hdr_b, json={"enabled": False}).status_code == 404
        assert client.delete(f"/api/admin/providers/{pid}", headers=hdr_b).status_code == 404
        assert client.post(f"/api/admin/providers/{pid}/sync", headers=hdr_b).status_code == 404
        assert client.post(f"/api/admin/providers/{pid}/sync-models", headers=hdr_b).status_code == 404
        assert client.post(f"/api/admin/providers/{pid}/models/toggle", headers=hdr_b, json={"enabled": False}).status_code == 404
        assert client.patch(f"/api/admin/models/{mid}", headers=hdr_b, json={"enabled": False}).status_code == 404
        assert client.put(f"/api/me/providers/{pid}/key", headers=hdr_b, json={"api_key": "fake-hijack"}).status_code == 404
        assert client.delete(f"/api/admin/providers/{pid}", headers=hdr_admin).status_code == 404

        # Runtime provider resolution, eligibility, ranking, and routing isolation
        db = await get_db()
        try:
            adapter = await get_provider(pid, db, user_id=user_a)
            assert isinstance(adapter, OpenAICompatProvider)
            assert adapter.base_url == base_url
            assert adapter.api_key == raw_secret

            with pytest.raises(ValueError):
                await get_provider(pid, db, user_id=user_b)

            elig_b = await check_candidate_eligibility(mid, pid, db, user_id=user_b)
            assert not elig_b
            assert elig_b.reason == "provider_private"

            overview_a = await build_ranking_overview(db, user_id=user_a)
            overview_b = await build_ranking_overview(db, user_id=user_b)
            assert any(m.model_id == mid for m in overview_a)
            assert all(m.model_id != mid for m in overview_b)

            invalidate_model_cache()
            cat_a = await load_routing_catalog(db, user_id=user_a)
            cat_b = await load_routing_catalog(db, user_id=user_b)
            cat_global = await load_routing_catalog(db, user_id=None)
            assert any(m["id"] == mid for m in cat_a)
            assert all(m["id"] != mid for m in cat_b)
            assert all(m["id"] != mid for m in cat_global)
        finally:
            await db.close()

        # Owner can update name and base_url
        updated_url = "https://api2.inferway.example/v1"
        patch_res = client.patch(
            f"/api/admin/providers/{pid}",
            headers=hdr_a,
            json={"name": "Inferway 2", "base_url": updated_url},
        )
        assert patch_res.status_code == 200, patch_res.text

        provs_a_after = client.get("/api/admin/providers", headers=hdr_a).json()
        prov_a_after = next(p for p in provs_a_after if p["id"] == pid)
        assert prov_a_after["name"] == "Inferway 2"
        assert prov_a_after["base_url"] == updated_url

        # Owner can delete custom provider; everything cleaned up
        del_res = client.delete(f"/api/admin/providers/{pid}", headers=hdr_a)
        assert del_res.status_code == 200
        assert all(p["id"] != pid for p in client.get("/api/admin/providers", headers=hdr_a).json())

        db = await get_db()
        try:
            async with db.execute("SELECT 1 FROM models WHERE provider_id = ?", (pid,)) as cur:
                assert await cur.fetchone() is None
            async with db.execute("SELECT 1 FROM user_api_keys WHERE provider_id = ?", (pid,)) as cur:
                assert await cur.fetchone() is None
        finally:
            await db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_url",
    [
        "http://api.inferway.example/v1",
        "https://127.0.0.1/v1",
        "https://localhost/v1",
        "https://169.254.169.254/latest/meta-data",
        "https://192.168.0.1/v1",
        "https://user:pass@api.inferway.example/v1",
    ],
)
async def test_custom_provider_blocks_unsafe_urls(bad_url: str):
    _user_a, tok_a, *_ = await _seed_users()
    client = _build_app()
    res = client.post(
        "/api/admin/providers",
        headers={"Authorization": f"Bearer {tok_a}"},
        json={"name": "Blocked", "base_url": bad_url, "api_key": "fake-url-test"},
    )
    assert res.status_code == 400, f"Expected 400 for {bad_url}, got {res.status_code}: {res.text}"


@pytest.mark.asyncio
async def test_cannot_delete_builtin_provider():
    _user_a, tok_a, _b, _tb, _adm, tok_admin = await _seed_users()
    db = await get_db()
    try:
        await db.execute(
            "INSERT OR IGNORE INTO providers (id, name, base_url, enabled, is_free) VALUES ('groq', 'Groq', 'https://api.groq.com/openai/v1', 1, 1)"
        )
        await db.commit()
    finally:
        await db.close()

    client = _build_app()
    assert client.delete("/api/admin/providers/groq", headers={"Authorization": f"Bearer {tok_a}"}).status_code == 404
    assert client.delete("/api/admin/providers/groq", headers={"Authorization": f"Bearer {tok_admin}"}).status_code == 404


@pytest.mark.asyncio
async def test_custom_provider_manual_model_when_sync_fails():
    user_a, tok_a, *_ = await _seed_users()
    client = _build_app()
    hdr_a = {"Authorization": f"Bearer {tok_a}"}

    with (
        patch("backend.providers.custom.is_safe_public_url", new=AsyncMock(return_value=True)),
        patch(
            "backend.providers.model_fetcher.ModelFetcher.fetch_generic",
            new=AsyncMock(side_effect=RuntimeError("404 /models not supported")),
        ),
    ):
        res = client.post(
            "/api/admin/providers",
            headers=hdr_a,
            json={
                "name": "ManualOnly",
                "base_url": "https://manual.example/v1",
                "api_key": "fake-manual",
                "manual_model_id": "qwen/qwen4-35b-a3b-uncensored",
            },
        )
        assert res.status_code == 201, res.text
        data = res.json()
        assert data["sync_warning"]
        pid = data["provider"]["id"]
        assert data["provider"]["models_count"] == 1

    models_a = client.get("/api/admin/models", headers=hdr_a).json()
    assert any(m["id"] == f"{pid}/qwen/qwen4-35b-a3b-uncensored" for m in models_a)
