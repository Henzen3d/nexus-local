# Project History

NexusLocal started as a private self-hosted chat interface for personal free-tier LLM keys and grew over more than 300 private commits into a multi-provider platform.

## Milestones Prior to Public Release

- **Core chat and provider adapters:** Built FastAPI WebSocket streaming, SQLite persistence, React + Zustand UI, and unified adapters for OpenAI-compatible providers, Google Gemini, and Cloudflare Workers AI.
- **Failover, quotas, and Fusion:** Added model families, HTTP 429 cooldowns, per-provider usage tracking, rankings, and concurrent multi-model Fusion with a referee model.
- **Artifacts and multimodal support:** Added split-screen HTML/SVG/code artifact rendering with versioning, file attachments, vision relay fallback, image generation, and `edge-tts` audio output.
- **Research and automation:** Added persistent web search with SSRF filtering, deep research workflows with coverage analysis, and a separate Playwright Chromium container for browser actions.
- **Projects and local RAG:** Added per-project workspaces with SHA-256 deduplication, FastEmbed local embeddings, context-capacity budgets, and strict cross-project isolation.
- **Memory and proactive research:** Added episodic fact separation, scheduled dream memory consolidation with snapshots and rollback, and an opt-in proactive assistant with turn-end delivery guards.
- **Security and deployment hardening:** Enforced required `JWT_SECRET`, bcrypt with dummy verification plus sliding-window login rate limits, role revalidation cache, signed attachment URLs, CORS and WebSocket `Origin` alignment, and Docker Compose persistence checks.
- **Internationalization and testing:** Expanded UI translations to 8 locales and built a test suite of 159 test files across backend pytest, frontend node tests, script security checks, and Playwright E2E specs.

## Clean Public Baseline (December 24, 2026)

During a pre-publication audit, older private commits were found to contain tracked local snapshots and configuration artifacts that do not belong in version control.

Actions taken before opening the repository:

1. Rotated affected credentials outside Git.
2. Moved runtime database files, storage, and secrets out of the checkout tree (documented in [docs/operations/persistent-data-migration.md](docs/operations/persistent-data-migration.md)).
3. Added automated sensitive-file and Docker build-context checks in `.github/workflows/protecao-arquivos.yml` and `scripts/check_sensitive_files.py`.
4. Published a single clean baseline snapshot on December 24, 2026.

Subsequent commits remove personal fixtures, hardcoded bootstrap admin usernames, unused draft assets, and outdated documentation, while adding automated CI checks.
