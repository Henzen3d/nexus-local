# Security Policy

## Implemented Controls

- **Authentication:** `backend/auth.py` requires a non-empty `JWT_SECRET` at startup and uses `PyJWT` (`pyjwt[crypto]>=2.9,<3`, replacing `python-jose`) with fixed `HS256`. Passwords use bcrypt via `passlib`. Login checks run a dummy bcrypt verification for unknown usernames to reduce timing-based account enumeration.
- **Rate Limiting:** `POST /api/auth/login` limits attempts with sliding windows per IP (10 / 15 min) and per username (5 / 15 min). `client_ip()` only trusts `CF-Connecting-IP`/`X-Forwarded-For`/`X-Real-IP` when the peer belongs to `TRUSTED_PROXY_CIDRS`. Public self-registration (`POST /api/auth/register`) returns `403`.
- **Authorization & Private Providers:** Roles are revalidated against SQLite with a 60-second cache so deleted or demoted accounts lose access quickly instead of waiting for 7-day JWT expiry. User-added custom OpenAI-compatible providers (`is_custom = 1`) are strictly isolated by `owner_user_id` across API endpoints, runtime resolution, ranking, smart routing, and failover.
- **Bootstrap Admin:** Optional promotion runs only when `BOOTSTRAP_ADMIN_USERNAME` is explicitly set in the environment, or through the local CLI (`backend/reset_admin_pwd.py`).
- **Attachments & Project Files:** Uploaded attachments are served through `GET /attachments/{path}` with HMAC-signed expiring URLs and path containment. Project file routes force active types (`text/html`, `image/svg+xml`, `application/javascript`, `application/json`) as `attachment` with strict CSP, enforce path containment, reject `?token=<JWT>` in query strings, and issue short-lived HMAC-signed URLs via `POST /api/projects/{project_id}/files/{file_id}/sign`. Uploads are read in bounded chunks to prevent unbounded memory consumption.
- **Sandboxes & Artifacts:** Diagram SVGs render via `<img src="data:image/svg+xml,...">` rather than `dangerouslySetInnerHTML`, and backend SVG sanitization strips `<style>`, embedded active tags, SMIL animations, and unquoted handlers. JSX/JS sandbox iframes escape `</script` (case-insensitive) and enforce a CSP `<meta>` tag in JSX sandboxes.
- **Origin, Host & CORS Enforcement:** HTTP CORS (explicit methods/headers allowlist) and WebSocket `/ws/chat` handshakes share `ALLOWED_ORIGINS` (`backend/ws_origin.py`). The WS origin helper restricts schemes to `http`/`https`, enforces scheme-port consistency when `Host` specifies `:80`/`:443`, and supports `NEXUS_WS_STRICT_ORIGINS=true`. Optional `TrustedHostMiddleware` is controlled by `NEXUS_ALLOWED_HOSTS` (preserving internal Docker/health-check hosts).
- **SSRF, TLS & Prompt Injection Safety:** `backend/net_safety.py` provides a pinned-DNS public-only `httpcore`/`httpx` transport (`PublicOnlyAsyncTransport`) closing DNS-rebinding TOCTOU in the web reader, custom OpenAI-compatible providers, and tool HTTP helpers (with manual redirect revalidation). Web reading enforces TLS verification by default (`WEB_READ_TLS_VERIFY=true`). Adaptive memory is wrapped in `<user_memory>` tags with delimiter escaping and explicit data-not-instructions rules.
- **Runtime Bounds & Hygiene:** WebSocket envelopes and `max_tokens` are validated and bounded, `/api/logs/tail` streams with a hard cap (`[1, 5000]`), unexpected 500/sync errors return generic messages rather than raw tracebacks/bodies, `init_db()` applies `chmod 0600` to SQLite files when supported by the OS, and `frontend/src/sw.ts` enforces same-origin URLs on notification clicks. `pytest` tooling lives in `backend/requirements-dev.txt`. `.github/workflows/protecao-arquivos.yml` runs `scripts/check_sensitive_files.py` and Docker build-context checks on pushes and pull requests.

## Test Data Isolation

`backend/tests/conftest.py` redirects `DB_PATH` to a temporary directory before importing `backend.database` and sets a test-only `JWT_SECRET`. Never point automated tests at a live database.

## Reporting a Vulnerability

If you find a security issue in this repository, please open a private security advisory on GitHub instead of posting details in a public issue. Do not include live credentials, tokens, or personal data in reports.
