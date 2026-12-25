# Architecture Overview

NexusLocal separates a Python FastAPI backend (`backend/`) from a React 18 TypeScript frontend (`frontend/`), backed by SQLite in WAL mode and local FastEmbed vectors. In deployment, Nginx serves the built frontend and proxies `/api/*` and `/ws/*` to the backend container over an isolated Docker network behind a Cloudflare Tunnel.

## Directory Layout

- `backend/main.py`: FastAPI application startup, router registration (25 routers), CORS config, and background job recovery.
- `backend/database.py`: SQLite schema initialization, incremental `ALTER TABLE` migrations, and query helpers.
- `backend/auth.py`, `backend/ws_origin.py`, `backend/rate_limit.py`: JWT verification, 60-second role revalidation cache, WebSocket `Origin` alignment, and sliding-window rate limiters.
- `backend/providers/`: Base adapter plus OpenAI-compatible, Google Gemini, and Cloudflare Workers AI clients with unified `RateLimitError` handling.
- `backend/ranking/`: Model families, exhaustion cooldowns, quota tracking, and smart router logic.
- `backend/orchestration/`: Context assembly and `resolve_and_stream()` failover loop.
- `backend/fusion/`: Concurrent multi-model execution and referee synthesis.
- `backend/projects/`: Project file ingestion, SHA-256 deduplication, FastEmbed indexing, vector search, and context budget assembly.
- `backend/memory.py`, `backend/memory_dream.py`, `backend/memory_sanitize.py`: Episodic facts, kinship separation rules, and scheduled memory consolidation with snapshots and rollback.
- `backend/proactive/`: Opt-in background interest detection, public-URL validation, synthesis, and turn-end delivery guards.
- `backend/deep_research.py`, `backend/web_search/`: Query planning, SSRF-safe page reading, coverage analysis, and report generation.
- `backend/attachments/`, `backend/vision_relay/`, `backend/image_gen/`, `backend/tts.py`, `backend/computer/`: Multimodal inputs, image fallback descriptions, speech synthesis, and Playwright CDP container control.
- `backend/routers/`: 25 HTTP and WebSocket routers.
- `frontend/src/`: React components, Zustand store (`store/useStore.ts`), HTTP/WS client (`api/`), 8 i18n locale files (`i18n/locales/`), design tokens (`tokens/`), and service worker (`sw.ts`).
- `scripts/`: Deployment helper (`deploy.sh`, `deploy.py`), storage mirror sync (`storage_sync.py`), and sensitive-file CI guard (`check_sensitive_files.py`).
- `tests/e2e/` and `tests/simulacao/`: Playwright specs and QA simulation scripts.

## Core Request Flows

### Chat Streaming and Failover

1. Client connects to `/ws/chat` with a JWT token. `backend/ws_origin.py` checks `Origin` against the same allowlist used by HTTP CORS.
2. `backend/orchestration/build_context.py` builds the prompt with system instructions, optional user memory, project context, attachments, and web search snippets.
3. `backend/orchestration/resolve_request.py` executes a bounded retry loop (configurable via `FAILOVER_MAX_ATTEMPTS`, default `7`, within a `45s` total budget and a `3s` minimum remaining retry budget). Model selection in `backend/ranking/failover.py` uses a two-tier cascade: same-family siblings ordered by `fallback_order`, then the highest-ranked eligible model outside the failed family, with a same-canonical cross-provider retry only as a last resort. On HTTP 429, `mark_model_exhausted()` records the cooldown and moves to the next candidate while notifying the client over WebSocket.
4. After streaming finishes, the backend detects artifacts, persists the message, and schedules background memory extraction through tracked jobs rather than untracked tasks.

### Fusion Mode

`backend/fusion/orchestrator.py` runs selected models concurrently with `asyncio.gather`, enforcing one model per provider (`UNIQUE(provider_id)`) to respect free-tier RPM limits. Intermediate responses stream status updates to the UI. Only the referee model's final answer enters the main artifact extractor.

### Project Workspaces and Local RAG

Each project tracks instructions, synthesized memory, and uploaded files. Uploads are hashed with SHA-256 to reject duplicates inside the same project. Context assembly follows a fixed precedence order:

1. Project instructions
2. Project memory
3. File contents (full text when within budget, or FastEmbed vector retrieval with an always-present file manifest when over budget)

All SQL and vector queries filter strictly by `project_id` and owner.

### Episodic and Dream Memory

Extracted facts are split between account identity (`identity.*`), family relationships (`family.*`), and scoped project context (`project.*`). Scheduled dream cycles merge, update, or archive old facts after creating a database snapshot so operators can roll back bad runs.

### Proactive Assistant

The proactive module is opt-in per user and controlled globally by a kill-switch. Research jobs validate target URLs against private or local network ranges before fetching, store logs without raw user text or synthesized output, and wait for the active chat turn to finish before delivery.

## Persistence and Deployment

- Production uses Docker Compose (`docker-compose.yml` or the external-data layout in `docker-compose.persistent.yml`).
- SQLite runs in WAL mode. Individual bind mounts for `.db`, `-wal`, and `-shm` require special care during recreation; `docker-compose.persistent.yml` mounts the whole database directory instead to avoid overlayfs loss.
- FastEmbed caches models on a persistent Docker volume (`fastembed_cache`).
- See [docs/operations/persistent-data-migration.md](operations/persistent-data-migration.md) for the migration procedure.

## Known Technical Debt

Several core files grew large during rapid iteration and are scheduled for incremental refactoring:

| File | Approx. Size | Refactor Direction |
| :--- | :--- | :--- |
| `frontend/src/index.css` | 461 KB | Split into domain stylesheets alongside design tokens. |
| `backend/database.py` | 268 KB | Separate schema migrations from per-domain repositories. |
| `frontend/src/components/AdminPanel.tsx` | 146 KB | Extract tabs into independent subcomponents. |
| `backend/routers/chat.py` | 133 KB | Move WebSocket lifecycle and message dispatch helpers into services. |
| `backend/fusion/orchestrator.py` | 128 KB | Separate scheduling, referee prompt building, and timeout recovery. |
| `frontend/src/store/useStore.ts` | 112 KB | Split into domain slices. |
| `backend/memory.py` | 105 KB | Separate parsing, prompt templates, and storage calls. |

Runtime dependency hygiene also has one known cleanup item: `pytest` and `pytest-asyncio` still live inside `backend/requirements.txt` and should move to a dedicated dev requirements file.
