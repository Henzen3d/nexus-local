# Security Policy

## Implemented Controls

- **Authentication:** `backend/auth.py` requires a non-empty `JWT_SECRET` at startup. Passwords use bcrypt via `passlib`. Login checks run a dummy bcrypt verification for unknown usernames to reduce timing-based account enumeration.
- **Rate Limiting:** `POST /api/auth/login` limits attempts with sliding windows per IP (10 / 15 min) and per username (5 / 15 min). Public self-registration (`POST /api/auth/register`) returns `403`.
- **Authorization:** Roles are revalidated against SQLite with a 60-second cache so deleted or demoted accounts lose access quickly instead of waiting for 7-day JWT expiry.
- **Bootstrap Admin:** Optional promotion runs only when `BOOTSTRAP_ADMIN_USERNAME` is explicitly set in the environment, or through the local CLI (`backend/reset_admin_pwd.py`).
- **Attachments:** Uploaded files are not mounted as public static assets. They are served through `GET /attachments/{path}` with HMAC-signed expiring URLs.
- **Origin Enforcement:** HTTP CORS and WebSocket `/ws/chat` handshakes share the same `ALLOWED_ORIGINS` helper in `backend/ws_origin.py`.
- **SSRF & Proactive Safety:** Web research and proactive readers block private and local URLs before fetching. Proactive logs exclude raw user text and synthesized output.
- **Repository Hygiene:** `.github/workflows/protecao-arquivos.yml` runs `scripts/check_sensitive_files.py` and Docker build-context checks on pushes and pull requests.

## Test Data Isolation

`backend/tests/conftest.py` redirects `DB_PATH` to a temporary directory before importing `backend.database` and sets a test-only `JWT_SECRET`. Never point automated tests at a live database.

## Reporting a Vulnerability

If you find a security issue in this repository, please open a private security advisory on GitHub instead of posting details in a public issue. Do not include live credentials, tokens, or personal data in reports.
