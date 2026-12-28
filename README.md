# NexusLocal

NexusLocal is a self-hosted, multi-provider AI chat platform built with FastAPI, React, TypeScript, and SQLite. It puts free-tier and commercial LLM APIs behind one local-first web app with WebSocket streaming, automatic failover, project RAG, memory consolidation, web research, and browser automation.

The system runs in a local Docker Compose deployment; Cloudflare Tunnel is optional and enabled with the `tunnel` Compose profile.

![CI](https://github.com/Henzen3d/nexus-local/actions/workflows/ci.yml/badge.svg)
![Security Guard](https://github.com/Henzen3d/nexus-local/actions/workflows/protecao-arquivos.yml/badge.svg)

![NexusLocal chat interface](docs/assets/nexuslocal-chat.png)

| Library | Artifacts |
| :---: | :---: |
| ![NexusLocal library view](docs/assets/nexuslocal-library.png) | ![NexusLocal artifacts view](docs/assets/nexuslocal-artifacts.png) |

*Screenshots captured with synthetic sample data. The geometric artwork labeled `FLUX.1` in the Library preview uses synthetic SVG placeholders.*

## Core Capabilities

| Area | What is implemented |
| :--- | :--- |
| Orchestration | WebSocket streaming (`/ws/chat`), two-tier failover (same-family siblings, then highest-ranked eligible model outside the family, with a same-canonical cross-provider last resort; default cap of 7 attempts within a 45s budget), HTTP 429 cooldowns, per-provider quotas, usage rankings, and parallel multi-model Fusion with a referee model. |
| Knowledge & Memory | Project workspaces with SHA-256 file deduplication, local FastEmbed retrieval, live context-capacity budgets, episodic user memory, and scheduled dream memory consolidation with snapshots and rollback. |
| Research & Tools | Persistent web search, multi-step deep research jobs, prompt enhancer, interactive HTML/SVG/code artifacts in a split panel, and Playwright browser automation in a separate container. |
| Multimodal & UI | Attachments with signed expiring URLs, vision relay fallback for non-vision models, image generation, edge-tts voice output, PWA support, and 8 i18n locales (`de-DE`, `en-US`, `es-419`, `es-ES`, `fr-FR`, `ja`, `ko`, `pt-BR`). |
| Security & Operations | Required `JWT_SECRET`, bcrypt with dummy verification for unknown usernames plus sliding-window login rate limits, role revalidation cache, CORS and WebSocket `Origin` checks, SSRF URL filtering on web reads, and a CI sensitive-file guard. |

## Architecture

```mermaid
flowchart LR
    Browser["Browser / PWA (React 18 + Vite)"] -->|HTTP / WS| Nginx["Nginx Proxy (nexus_frontend)"]
    Nginx --> API["FastAPI Backend (nexus_backend)"]
    API --> DB[("SQLite WAL + FastEmbed")]
    API --> Providers["LLM Adapters (OpenAI-compat, Gemini, Cloudflare)"]
    API --> BrowserUse["Playwright Chromium Container (nexus_computer)"]
```

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for module boundaries, request flow, database persistence, and known technical debt.

## Quick Start

Public self-registration is disabled (`POST /api/auth/register` returns `403`). You need to set `JWT_SECRET` in `.env` and create the first admin account after booting.

### Option 1: Docker Compose

```bash
git clone https://github.com/Henzen3d/nexus-local.git
cd nexus-local
cp .env.example .env
```

Generate a secret and put it into `JWT_SECRET=` in `.env`:

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(32))"
```

Pre-create the three SQLite bind-mount files (Compose uses `create_host_path: false` to prevent creating directories instead of database files):

```bash
# macOS / Linux
touch backend/nexuslocal.db backend/nexuslocal.db-wal backend/nexuslocal.db-shm
```

```powershell
# Windows (PowerShell)
New-Item -ItemType File -Force backend/nexuslocal.db, backend/nexuslocal.db-wal, backend/nexuslocal.db-shm | Out-Null
```

Start the stack and create the initial admin user:

```bash
docker compose up -d --build
docker exec -it nexus_backend python backend/reset_admin_pwd.py admin "change-this-password"
```

Open `http://localhost:8080`, sign in, and add provider API keys in Settings. To enable the optional Cloudflare Tunnel container (after setting `CLOUDFLARE_TOKEN` in `.env`), run `docker compose --profile tunnel up -d`.

### Option 2: Local Development

```bash
git clone https://github.com/Henzen3d/nexus-local.git
cd nexus-local
cp .env.example .env
# Set JWT_SECRET in .env before running the startup script
./start.sh
```

On Windows, run `start.bat` from the repository root. After the first start, create an admin account:

```bash
.venv/bin/python backend/reset_admin_pwd.py admin "change-this-password"
```

Open `http://localhost:5173`, sign in, and add provider API keys in Settings.

## Testing & Quality Gates

The repository contains 159 test files across backend, frontend, scripts, and end-to-end specs: 117 backend pytest modules (961 `test_*` functions), 35 frontend test files, 4 script and security test suites, and 3 Playwright E2E specs under `tests/e2e/`.

Backend tests point `DB_PATH` at a temporary SQLite directory set up in `backend/tests/conftest.py`. Note that `conftest.py` currently includes a temporary teardown reaper for orphaned `aiosqlite` threads while explicit connection ownership cleanup is tracked as follow-up debt.

GitHub Actions currently runs:
- `CI`: `backend/tests`, `scripts/tests/test_check_sensitive_files.py`, `scripts/tests/test_persistent_data_migration.py`, and frontend tests, `tsc --noEmit`, production build, and `check:i18n:all` (warn-only usage audit).
- `Proteção de arquivos`: `scripts/tests/test_check_sensitive_files.py` and `scripts/tests/test_build_context.py`.

`scripts/tests/test_deploy.py` and the 3 mocked UI Playwright specs under `tests/e2e/` are not yet wired into CI (tracked in issue #4).

```bash
# Backend unit and integration tests
python -m pytest backend/tests -q

# Security guard and migration script tests
python -m unittest scripts/tests/test_check_sensitive_files.py scripts/tests/test_persistent_data_migration.py -v

# Frontend unit tests, TypeScript check, production build, and i18n usage audit (warn-only)
cd frontend
npm ci
npm test
npx tsc --noEmit
npm run build
npm run check:i18n:all
```

## Repository History & Security Hygiene

NexusLocal was developed privately over more than 300 commits before this public release. A pre-publication audit found tracked local snapshots and personal configuration artifacts inside older private commits.

To avoid publishing a rewritten history with leftover risk, I rotated affected credentials, moved runtime data and secrets out of the repository tree, added a CI guard for sensitive paths and Docker build contexts (`.github/workflows/protecao-arquivos.yml` and `scripts/check_sensitive_files.py`), and published a clean baseline snapshot on December 24, 2026.

All ongoing changes continue publicly from that baseline. See [HISTORY.md](HISTORY.md) for the milestone summary prior to public release and [SECURITY.md](SECURITY.md) for security controls.

## Active Roadmap & Known Technical Debt

- **Modularize large files:** Split `backend/database.py` (268 KB), `backend/routers/chat.py` (133 KB), `backend/fusion/orchestrator.py` (128 KB), `frontend/src/components/AdminPanel.tsx` (146 KB), `frontend/src/store/useStore.ts` (112 KB), and `frontend/src/index.css` (461 KB) into focused modules.
- **Playwright in CI:** Run the `tests/e2e/` specs in GitHub Actions against an ephemeral backend with a mock LLM provider.
- **Dependency split:** Move `pytest` and `pytest-asyncio` out of `backend/requirements.txt` into a separate dev requirements file.
- **Artifact sandbox hardening:** Tighten preview iframe isolation and expand automated security regression checks.
- **External connectors:** Finish offline-validated integrations for read-only workspace tools.

## License

MIT. See [LICENSE](LICENSE).
