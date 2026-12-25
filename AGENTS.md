# Repository Guidelines for AI Coding Agents

These guidelines cover engineering conventions and invariants for contributors and automated coding agents working in this repository.

## Safety & Test Isolation

- Never run `pytest`, unit tests, or ad-hoc scripts against a live production SQLite database. `backend/tests/conftest.py` redirects `DB_PATH` to a temporary directory before importing `backend.database`.
- Never commit `.env` files, database snapshots, logs, API keys, or personal data. Run `scripts/check_sensitive_files.py --staged` before committing and `--range <base_sha> <head_sha>` before pushing.
- Use synthetic test data and temporary databases for development and automated testing.

## Backend Conventions (Python / FastAPI)

- Use Python 3.11+ inside the project virtual environment (`.venv`).
- Add new tables and columns via idempotent incremental migrations inside `init_db()` in `backend/database.py`.
- Create SQLite indexes on migrated columns after their `ALTER TABLE` blocks, not inside the initial `CREATE TABLE` DDL.
- Keep secrets out of logs; use `backend/logging_config.py` and never log raw user prompts, tokens, or synthesized private content.
- Proactive research (`backend/proactive/`) must remain opt-in per user, validate target URLs against private/local ranges before fetching, and wait for the active chat turn to finish before delivery.
- Track background proactive tasks through `service.track_task(...)` rather than untracked `asyncio.create_task` calls.

## Frontend Conventions (React / TypeScript)

- Prefer vanilla CSS and existing design tokens (`var(--primary)`, `var(--surface-soft)`, `var(--hairline)`, `var(--ink)`). Do not add Tailwind CSS without an explicit request.
- Keep UI text localized across the files in `frontend/src/i18n/locales/`. `npm run check:i18n` checks locale key parity for `proactive.*`, while `npm run check:i18n:all` runs with `--warn-only` to report literal key usage issues.
- Ensure `npm run test`, `npx tsc --noEmit`, and `npm run build` pass before committing frontend changes.

## Operations & Persistence

- Runtime deployment uses Docker Compose (`docker-compose.yml` or the external-data layout in `docker-compose.persistent.yml`). See [docs/operations/persistent-data-migration.md](docs/operations/persistent-data-migration.md) and [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).
- Before any production deployment, verify SQLite integrity with `PRAGMA integrity_check;` and take an online backup outside the repository checkout.
- Confirm the active Docker mount layout via `bash scripts/deploy.sh` without arguments before applying updates.
