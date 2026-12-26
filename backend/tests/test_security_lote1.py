import io
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI, HTTPException, UploadFile
from fastapi.testclient import TestClient

from backend.auth import create_access_token
from backend.database import get_db, init_db
from backend.providers.model_fetcher import ModelFetcher
from backend.routers import admin as admin_router_mod
from backend.routers import enhancer as enhancer_router_mod
from backend.routers import logs as logs_router_mod
from backend.routers import projects as projects_router_mod
from backend.routers.attachments import router as attachments_router
from backend.routers.chat import MAX_TURN_TOKENS, clamp_max_tokens
from backend.tools.security import sanitize_svg
from backend.web_search.reader import _tls_verify_enabled


# ── SEC-13: projects.py XSS / CSP / containment / bounded upload ─────────────

@pytest.mark.asyncio
async def test_projects_serves_active_types_as_attachment_with_csp(tmp_path, monkeypatch):
    await init_db()
    db = await get_db()
    storage = tmp_path / "project_files"
    project_dir = storage / "proj_sec_1"
    project_dir.mkdir(parents=True)
    html_file = project_dir / "payload.html"
    html_file.write_text("<h1>hi</h1>", encoding="utf-8")
    svg_file = project_dir / "pic.svg"
    svg_file.write_text("<svg xmlns='http://www.w3.org/2000/svg'></svg>", encoding="utf-8")
    pdf_file = project_dir / "doc.pdf"
    pdf_file.write_bytes(b"%PDF-1.4\n%%EOF\n")
    outside_file = tmp_path / "secret.txt"
    outside_file.write_text("outside", encoding="utf-8")

    uid = str(uuid.uuid4())
    uname = f"sec_u_{uuid.uuid4().hex[:6]}"
    try:
        await db.execute(
            "INSERT INTO users (id, username, password_hash, role) VALUES (?, ?, 'x', 'user')",
            (uid, uname),
        )
        await db.execute(
            "INSERT INTO projects (id, user_id, name) VALUES (?, ?, ?)",
            ("proj_sec_1", uid, "SecTest"),
        )
        for fid, fname, fmime, fpath in [
            ("f_html", "payload.html", "text/html", str(html_file)),
            ("f_svg", "pic.svg", "image/svg+xml", str(svg_file)),
            ("f_pdf", "doc.pdf", "application/pdf", str(pdf_file)),
            ("f_out", "secret.txt", "text/plain", str(outside_file)),
        ]:
            await db.execute(
                """INSERT INTO project_files (id, project_id, filename, mime_type, raw_path, extracted_text)
                   VALUES (?, 'proj_sec_1', ?, ?, ?, NULL)""",
                (fid, fname, fmime, fpath),
            )
        await db.commit()
    finally:
        await db.close()

    monkeypatch.setattr(projects_router_mod, "STORAGE_ROOT", storage)
    app = FastAPI()
    app.include_router(projects_router_mod.router)
    client = TestClient(app)
    token = create_access_token(uid, uname, "user")
    hdr = {"Authorization": f"Bearer {token}"}

    # HTML & SVG must be forced as attachment with sandbox CSP
    for fid in ("f_html", "f_svg"):
        r = client.get(f"/api/projects/proj_sec_1/files/{fid}/content", headers=hdr)
        assert r.status_code == 200
        assert r.headers["content-disposition"].startswith("attachment")
        assert "sandbox" in r.headers["content-security-policy"]
        assert r.headers["x-content-type-options"] == "nosniff"
        assert r.headers["cache-control"].startswith("private")

    # PDF remains inline with PDF-compatible CSP
    r_pdf = client.get("/api/projects/proj_sec_1/files/f_pdf/content", headers=hdr)
    assert r_pdf.status_code == 200
    assert r_pdf.headers["content-disposition"].startswith("inline")
    assert "object-src 'self'" in r_pdf.headers["content-security-policy"]

    # Path outside STORAGE_ROOT must not be served
    r_out = client.get("/api/projects/proj_sec_1/files/f_out/content", headers=hdr)
    assert r_out.status_code == 404


@pytest.mark.asyncio
async def test_read_upload_bounded_rejects_oversize():
    upload = UploadFile(filename="big.bin", file=io.BytesIO(b"x" * 2048))
    with pytest.raises(HTTPException) as exc:
        await projects_router_mod._read_upload_bounded(upload, 1024)
    assert exc.value.status_code == 400


# ── SEC-18: attachments bounded read + safe error ────────────────────────────

@pytest.mark.asyncio
async def test_attachments_upload_rejects_oversize_chunked(monkeypatch):
    await init_db()
    db = await get_db()
    uid = str(uuid.uuid4())
    uname = f"att_u_{uuid.uuid4().hex[:6]}"
    try:
        await db.execute(
            "INSERT INTO users (id, username, password_hash, role) VALUES (?, ?, 'x', 'user')",
            (uid, uname),
        )
        await db.commit()
    finally:
        await db.close()

    monkeypatch.setattr("backend.routers.attachments.MAX_FILE_SIZE_BYTES", 1024)
    app = FastAPI()
    app.include_router(attachments_router)
    client = TestClient(app)
    token = create_access_token(uid, uname, "user")

    r = client.post(
        "/api/attachments/upload",
        headers={"Authorization": f"Bearer {token}"},
        data={"model_id": "m1"},
        files={"file": ("big.txt", b"a" * 2048, "text/plain")},
    )
    assert r.status_code == 400


# ── SEC-01: sanitize_svg strips style, SMIL, iframe, unquoted handlers ───────

def test_sanitize_svg_defense_in_depth():
    dirty = (
        '<svg xmlns="http://www.w3.org/2000/svg" onload=alert(1)>'
        '<style>body{display:none}</style>'
        '<animate attributeName="href" values="javascript:alert(1)" />'
        '<set attributeName="onmouseover" to="alert(1)" />'
        '<iframe src="https://evil.example"></iframe>'
        '<a href=javascript:alert(1)>click</a>'
        '<rect width="10" height="10" />'
        '</svg>'
    )
    clean = sanitize_svg(dirty)
    lower = clean.lower()
    assert "<style" not in lower
    assert "<animate" not in lower
    assert "<set" not in lower
    assert "<iframe" not in lower
    assert "onload=" not in lower
    assert "javascript:" not in lower
    assert "<rect" in lower


# ── SEC-02: TLS verification default enabled ─────────────────────────────────

def test_reader_tls_verify_defaults_true(monkeypatch):
    monkeypatch.delenv("WEB_READ_TLS_VERIFY", raising=False)
    assert _tls_verify_enabled() is True
    monkeypatch.setenv("WEB_READ_TLS_VERIFY", "false")
    assert _tls_verify_enabled() is False
    monkeypatch.setenv("WEB_READ_TLS_VERIFY", "0")
    assert _tls_verify_enabled() is False
    monkeypatch.setenv("WEB_READ_TLS_VERIFY", "true")
    assert _tls_verify_enabled() is True


# ── SEC-05: clamp_max_tokens edge cases ──────────────────────────────────────

def test_clamp_max_tokens():
    assert clamp_max_tokens(None, voice_mode=False) is None
    assert clamp_max_tokens(None, voice_mode=True) == 220
    assert clamp_max_tokens("", voice_mode=False) is None
    assert clamp_max_tokens("abc", voice_mode=False) is None
    assert clamp_max_tokens("abc", voice_mode=True) == 220
    assert clamp_max_tokens(True, voice_mode=False) is None
    assert clamp_max_tokens(0, voice_mode=False) is None
    assert clamp_max_tokens(-50, voice_mode=False) is None
    assert clamp_max_tokens(512, voice_mode=False) == 512
    assert clamp_max_tokens(999_999, voice_mode=False) == MAX_TURN_TOKENS


# ── SEC-11 & SEC-06: logs clamping + generic error responses ─────────────────

@pytest.mark.asyncio
async def test_logs_tail_clamps_and_sanitizes_errors(tmp_path, monkeypatch):
    await init_db()
    db = await get_db()
    uid = str(uuid.uuid4())
    uname = f"adm_l_{uuid.uuid4().hex[:6]}"
    try:
        await db.execute(
            "INSERT INTO users (id, username, password_hash, role) VALUES (?, ?, 'x', 'admin')",
            (uid, uname),
        )
        await db.commit()
    finally:
        await db.close()

    log_file = tmp_path / "app.log"
    log_file.write_text("\n".join(f"2026-12-25 10:00:00 [INFO] line {i}" for i in range(10)), encoding="utf-8")
    monkeypatch.setenv("NEXUS_LOG_FILE", str(log_file))

    app = FastAPI()
    app.include_router(logs_router_mod.router)
    client = TestClient(app)
    hdr = {"Authorization": f"Bearer {create_access_token(uid, uname, 'admin')}"}

    r_zero = client.get("/api/logs/tail?lines=0", headers=hdr)
    assert r_zero.status_code == 200
    assert len(r_zero.json()["lines"]) == 1
    assert r_zero.json()["total_lines"] == 10

    r_huge = client.get("/api/logs/tail?lines=999999999", headers=hdr)
    assert r_huge.status_code == 200
    assert len(r_huge.json()["lines"]) == 10


@pytest.mark.asyncio
async def test_model_fetcher_does_not_leak_raw_body():
    fake_resp = SimpleNamespace(status_code=500, text="INTERNAL_SECRET_TRACEBACK_XYZ")
    mock_client = AsyncMock()
    mock_client.get = AsyncMock(return_value=fake_resp)
    mock_cm = MagicMock()
    mock_cm.__aenter__ = AsyncMock(return_value=mock_client)
    mock_cm.__aexit__ = AsyncMock(return_value=False)

    with patch("backend.providers.model_fetcher.httpx.AsyncClient", return_value=mock_cm):
        with pytest.raises(Exception) as exc:
            await ModelFetcher.fetch_generic("https://example.invalid/v1", "fake-key")
    assert "INTERNAL_SECRET_TRACEBACK_XYZ" not in str(exc.value)
    assert "500" in str(exc.value)


@pytest.mark.asyncio
async def test_admin_sync_all_hides_raw_exception(monkeypatch):
    await init_db()
    db = await get_db()
    uid = str(uuid.uuid4())
    uname = f"u_err_{uuid.uuid4().hex[:6]}"
    try:
        await db.execute(
            "INSERT INTO users (id, username, password_hash, role) VALUES (?, ?, 'x', 'user')",
            (uid, uname),
        )
        await db.commit()
    finally:
        await db.close()

    fake_db = MagicMock()
    fake_db.execute = MagicMock(side_effect=RuntimeError("LEAKED_DB_PATH_/app/secret"))
    fake_db.close = AsyncMock()
    monkeypatch.setattr(admin_router_mod, "get_db", AsyncMock(return_value=fake_db))
    app = FastAPI()
    app.include_router(admin_router_mod.router)
    client = TestClient(app)
    hdr = {"Authorization": f"Bearer {create_access_token(uid, uname, 'user')}"}

    r = client.post("/api/admin/providers/sync", headers=hdr)
    assert r.status_code == 500
    assert "LEAKED_DB_PATH" not in r.text


@pytest.mark.asyncio
async def test_enhancer_hides_raw_provider_exception(monkeypatch):
    await init_db()
    db = await get_db()
    uid = str(uuid.uuid4())
    uname = f"u_enh_{uuid.uuid4().hex[:6]}"
    try:
        await db.execute(
            "INSERT INTO users (id, username, password_hash, role) VALUES (?, ?, 'x', 'user')",
            (uid, uname),
        )
        await db.commit()
    finally:
        await db.close()

    async def _boom(**_kwargs):
        raise RuntimeError("RAW_PROVIDER_STACK_TOKEN_LEAK")
        yield  # pragma: no cover

    fake_provider = SimpleNamespace(stream_chat=_boom)
    monkeypatch.setattr(enhancer_router_mod, "get_provider", AsyncMock(return_value=fake_provider))
    monkeypatch.setattr(enhancer_router_mod, "get_model_name", AsyncMock(return_value="m"))
    monkeypatch.setattr(enhancer_router_mod, "check_and_deactivate_model", AsyncMock())
    monkeypatch.setattr(
        enhancer_router_mod,
        "_get_config",
        AsyncMock(return_value={
            "enhancer_provider_id": "p1",
            "enhancer_model_id": "m1",
            "enhancer_enabled": True,
            "enhancer_system_prompt": "sys",
        }),
    )

    app = FastAPI()
    app.include_router(enhancer_router_mod.router)
    client = TestClient(app)
    hdr = {"Authorization": f"Bearer {create_access_token(uid, uname, 'user')}"}

    r = client.post("/api/enhancer/process", headers=hdr, json={"prompt": "oi"})
    assert r.status_code == 502
    assert "RAW_PROVIDER_STACK_TOKEN_LEAK" not in r.text
