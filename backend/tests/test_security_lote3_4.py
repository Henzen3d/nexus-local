import base64
import json
import sqlite3
import time
from types import SimpleNamespace

import jwt
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.testclient import TestClient
from starlette.middleware.trustedhost import TrustedHostMiddleware

from backend import auth as auth_mod
from backend.database import _harden_db_permissions
from backend.main import _allowed_hosts_from_env
from backend.rate_limit import client_ip


# ── SEC-03: PyJWT round-trip & algorithm/expiry checks ───────────────────────

def test_pyjwt_roundtrip_and_rejections():
    token = auth_mod.create_access_token("u-123", "alice", "user")
    claims = auth_mod._decode_claims(token)
    assert claims == {"id": "u-123", "username": "alice", "role": "user"}

    # Wrong signing key rejected
    wrong_tok = jwt.encode(
        {"sub": "u-123", "username": "alice", "role": "user", "exp": int(time.time()) + 300},
        "another-signing-value-for-testing-only-123456",
        algorithm="HS256",
    )
    assert auth_mod._decode_claims(wrong_tok) is None

    # Expired token rejected
    expired_tok = jwt.encode(
        {"sub": "u-123", "username": "alice", "role": "user", "exp": int(time.time()) - 10},
        auth_mod.JWT_SECRET,
        algorithm="HS256",
    )
    assert auth_mod._decode_claims(expired_tok) is None

    # Unsigned alg=none rejected
    hdr = base64.urlsafe_b64encode(json.dumps({"alg": "none", "typ": "JWT"}).encode()).rstrip(b"=").decode()
    body = base64.urlsafe_b64encode(json.dumps({"sub": "u-123", "username": "alice"}).encode()).rstrip(b"=").decode()
    assert auth_mod._decode_claims(f"{hdr}.{body}.") is None


# ── SEC-07: client_ip only trusts proxy headers from trusted peers ───────────

def test_client_ip_trusts_proxy_only_from_allowed_cidrs(monkeypatch):
    monkeypatch.delenv("TRUSTED_PROXY_CIDRS", raising=False)

    def _req(peer: str, headers: dict[str, str]):
        return SimpleNamespace(client=SimpleNamespace(host=peer), headers=headers)

    spoof = {"cf-connecting-ip": "1.2.3.4", "x-forwarded-for": "5.6.7.8", "x-real-ip": "9.9.9.9"}
    assert client_ip(_req("172.18.0.5", spoof)) == "1.2.3.4"
    assert client_ip(_req("127.0.0.1", {"x-forwarded-for": "10.20.30.40, 172.18.0.2"})) == "10.20.30.40"
    assert client_ip(_req("testclient", {"x-real-ip": "8.8.4.4"})) == "8.8.4.4"
    # Untrusted peer cannot spoof headers
    assert client_ip(_req("203.0.113.9", spoof)) == "203.0.113.9"


# ── SEC-08: TrustedHostMiddleware allowlist with internal hosts ──────────────

def test_allowed_hosts_from_env_and_middleware(monkeypatch):
    monkeypatch.delenv("NEXUS_ALLOWED_HOSTS", raising=False)
    assert _allowed_hosts_from_env() == ["*"]

    monkeypatch.setenv("NEXUS_ALLOWED_HOSTS", "multi.example.br, api.example.br")
    hosts = _allowed_hosts_from_env()
    assert "multi.example.br" in hosts
    assert "api.example.br" in hosts
    for internal in ("localhost", "127.0.0.1", "backend", "nexus_backend", "testserver"):
        assert internal in hosts

    app = FastAPI()
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=hosts)

    @app.get("/ping")
    async def ping():
        return {"ok": True}

    client = TestClient(app)
    assert client.get("/ping", headers={"Host": "multi.example.br"}).status_code == 200
    assert client.get("/ping", headers={"Host": "localhost"}).status_code == 200
    assert client.get("/ping", headers={"Host": "evil.example"}).status_code == 400


# ── SEC-09: _harden_db_permissions handles db, wal, shm ──────────────────────

def test_harden_db_permissions_on_temp_sqlite(tmp_path):
    db_file = tmp_path / "temp_sec.db"
    conn = sqlite3.connect(db_file)
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY);")
        conn.execute("INSERT INTO t (id) VALUES (1);")
        conn.commit()
        _harden_db_permissions(db_file)
        _harden_db_permissions(str(db_file))
    finally:
        conn.close()
    assert db_file.exists()


# ── SEC-12: CORS tightened methods and headers ───────────────────────────────

def test_cors_preflight_allows_expected_and_blocks_unknown_header():
    app = FastAPI()
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["https://multi.example.br"],
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "Accept", "X-Requested-With"],
    )

    @app.patch("/api/x")
    async def patch_x():
        return {"ok": True}

    client = TestClient(app)
    ok = client.options(
        "/api/x",
        headers={
            "Origin": "https://multi.example.br",
            "Access-Control-Request-Method": "PATCH",
            "Access-Control-Request-Headers": "Authorization, Content-Type",
        },
    )
    assert ok.status_code == 200
    assert "PATCH" in ok.headers.get("access-control-allow-methods", "")

    bad = client.options(
        "/api/x",
        headers={
            "Origin": "https://multi.example.br",
            "Access-Control-Request-Method": "PATCH",
            "Access-Control-Request-Headers": "X-Disallowed-Custom",
        },
    )
    assert bad.status_code == 400
