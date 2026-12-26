import asyncio
import aiosqlite
import json
import os
import re
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from backend import db_guard
from backend.db_guard import DatabaseNotReadyError
from backend.logging_config import get_logger

logger = get_logger(__name__)

# Caminho do banco. Sobrescrevível por env (DB_PATH) para testes e deploys
# com volume separado; o padrão continua sendo backend/nexuslocal.db.
DB_PATH = Path(os.getenv("DB_PATH") or (Path(__file__).parent / "nexuslocal.db"))


# ── Proteção opt-in para dados persistentes (etapas 00.5A/00.5B) ─────────────
# A implementação vive em backend/db_guard.py (somente stdlib) para ser
# reaproveitada por scripts e pelo ensaio Docker. Os wrappers abaixo leem
# DB_PATH em tempo de chamada, então testes podem redirecioná-lo.
def database_readiness(path: "str | Path | None" = None) -> Optional[str]:
    """Motivo curto quando o banco não está pronto; ``None`` quando ok."""
    return db_guard.database_readiness(path or DB_PATH)


def validate_existing_database(path: "str | Path | None" = None) -> None:
    """Levanta DatabaseNotReadyError quando o banco não está pronto."""
    db_guard.validate_existing_database(path or DB_PATH)


def enforce_existing_database(path: "str | Path | None" = None) -> None:
    """Aplica a validação apenas com DB_REQUIRE_EXISTING ativo."""
    db_guard.enforce_existing_database(path or DB_PATH)


SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS providers (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    base_url    TEXT NOT NULL,
    api_key     TEXT DEFAULT '',
    enabled     INTEGER DEFAULT 1,
    is_free     INTEGER DEFAULT 0,
    is_local    INTEGER DEFAULT 0,
    share_admin_key INTEGER DEFAULT 0,  -- 1 = admin compartilha esta chave com outros usuários
    created_at  TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS models (
    id             TEXT PRIMARY KEY,
    provider_id    TEXT NOT NULL REFERENCES providers(id) ON DELETE CASCADE,
    name           TEXT NOT NULL,
    display_name   TEXT NOT NULL,
    context_length INTEGER DEFAULT 8192,
    context_source TEXT DEFAULT 'default',
    confirmed_free INTEGER DEFAULT 0,
    enabled        INTEGER DEFAULT 1
);

CREATE TABLE IF NOT EXISTS users (
    id            TEXT PRIMARY KEY,
    username      TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    email         TEXT UNIQUE,
    phone         TEXT,
    role          TEXT DEFAULT 'user',
    created_at    TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS user_api_keys (
    user_id     TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    provider_id TEXT NOT NULL REFERENCES providers(id) ON DELETE CASCADE,
    api_key     TEXT NOT NULL,
    PRIMARY KEY (user_id, provider_id)
);

CREATE TABLE IF NOT EXISTS user_provider_settings (
    user_id     TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    provider_id TEXT NOT NULL REFERENCES providers(id) ON DELETE CASCADE,
    enabled     INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (user_id, provider_id)
);

CREATE TABLE IF NOT EXISTS user_model_settings (
    user_id     TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    model_id    TEXT NOT NULL REFERENCES models(id) ON DELETE CASCADE,
    enabled     INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (user_id, model_id)
);

CREATE TABLE IF NOT EXISTS conversations (
    id          TEXT PRIMARY KEY,
    user_id     TEXT REFERENCES users(id) ON DELETE CASCADE,
    title       TEXT DEFAULT 'Nova conversa',
    model_id    TEXT,
    provider_id TEXT,
    is_favorite INTEGER DEFAULT 0,
    favorited_at TEXT DEFAULT NULL,
    created_at  TEXT DEFAULT (datetime('now')),
    updated_at  TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS messages (
    id              TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    role            TEXT NOT NULL CHECK(role IN ('user','assistant','system')),
    content         TEXT NOT NULL,
    model_id        TEXT,
    provider        TEXT,
    created_at      TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_messages_conversation ON messages(conversation_id, created_at);

CREATE TABLE IF NOT EXISTS cache_exact (
    id          TEXT PRIMARY KEY,
    hash        TEXT NOT NULL,
    model_id    TEXT NOT NULL,
    response    TEXT NOT NULL,
    token_est   INTEGER DEFAULT 0,
    hits        INTEGER DEFAULT 0,
    last_hit    TEXT,
    created_at  TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_cache_exact_hash ON cache_exact(hash, model_id);

CREATE TABLE IF NOT EXISTS cache_semantic (
    id          TEXT PRIMARY KEY,
    prompt_text TEXT NOT NULL,
    embedding   BLOB NOT NULL,
    response    TEXT NOT NULL,
    model_id    TEXT NOT NULL,
    token_est   INTEGER DEFAULT 0,
    hits        INTEGER DEFAULT 0,
    similarity  REAL DEFAULT 0.0,
    last_hit    TEXT,
    created_at  TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_cache_semantic_model ON cache_semantic(model_id);

CREATE TABLE IF NOT EXISTS cache_settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sync_log (
    id              TEXT PRIMARY KEY,
    provider_id     TEXT NOT NULL REFERENCES providers(id) ON DELETE CASCADE,
    synced_at       TEXT DEFAULT (datetime('now')),
    models_updated  INTEGER DEFAULT 0,
    status          TEXT DEFAULT 'ok',
    error_msg       TEXT
);

CREATE TABLE IF NOT EXISTS model_overrides (
    model_id        TEXT PRIMARY KEY,
    context_length  INTEGER NOT NULL,
    set_at          TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS enhancer_config (
    id                      INTEGER PRIMARY KEY DEFAULT 1,
    enhancer_provider_id    TEXT,
    enhancer_model_id       TEXT,
    enhancer_enabled        INTEGER DEFAULT 1,
    enhancer_system_prompt  TEXT
);

CREATE TABLE IF NOT EXISTS fusion_config (
    id                  INTEGER PRIMARY KEY DEFAULT 1,
    judge_provider_id   TEXT NOT NULL,
    judge_model_id      TEXT NOT NULL,
    judge_system_prompt TEXT,
    enabled             INTEGER DEFAULT 1,
    grounding_enabled   INTEGER DEFAULT 1
);

CREATE TABLE IF NOT EXISTS fusion_models (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    provider_id TEXT NOT NULL,
    model_id    TEXT NOT NULL,
    position    INTEGER DEFAULT 0,
    UNIQUE(provider_id)
);

CREATE TABLE IF NOT EXISTS artifacts (
    id                TEXT PRIMARY KEY,
    conv_id           TEXT NOT NULL,
    msg_id            TEXT,
    type              TEXT NOT NULL,
    title             TEXT NOT NULL DEFAULT 'Artifact',
    content           TEXT NOT NULL,
    version           INTEGER DEFAULT 1,
    artifact_group_id TEXT,           -- agrupa todas as versões do mesmo artifact lógico
    visibility        TEXT DEFAULT 'Privado',
    view_count        INTEGER DEFAULT 0,
    thumbnail         TEXT DEFAULT NULL,
    created_at        TEXT DEFAULT (datetime('now')),
    FOREIGN KEY (conv_id) REFERENCES conversations(id) ON DELETE CASCADE,
    FOREIGN KEY (msg_id) REFERENCES messages(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_artifacts_conv ON artifacts(conv_id);

CREATE TABLE IF NOT EXISTS attachments (
    id              TEXT PRIMARY KEY,
    message_id      TEXT REFERENCES messages(id) ON DELETE CASCADE,
    filename        TEXT NOT NULL,
    mime_type       TEXT NOT NULL,
    file_type       TEXT NOT NULL,        -- 'document' | 'image'
    size_bytes      INTEGER NOT NULL,
    file_hash       TEXT NOT NULL,
    extracted_text  TEXT,                 -- NULL for images
    storage_path    TEXT NOT NULL,        -- relative to storage/attachments
    thumbnail_path  TEXT,                 -- only for images
    created_at      TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_attachments_message ON attachments(message_id);

CREATE TABLE IF NOT EXISTS vision_relay_config (
    id                  INTEGER PRIMARY KEY DEFAULT 1,
    relay_provider_id   TEXT,
    relay_model_id      TEXT,
    relay_system_prompt TEXT DEFAULT 'Você é um sistema de descrição de imagens. Descreva a imagem em detalhes objetivos e completos: objetos, pessoas, texto visível (transcreva literalmente), cores, contexto da cena, e qualquer informação relevante. Seja exaustivo mas direto. Não faça julgamentos de valor. Não adicione introduções como "esta imagem mostra". Vá direto à descrição.',
    enabled             INTEGER DEFAULT 1,
    cache_descriptions  INTEGER DEFAULT 1
);

CREATE TABLE IF NOT EXISTS vision_descriptions_cache (
    file_hash    TEXT PRIMARY KEY,
    description  TEXT NOT NULL,
    relay_model  TEXT NOT NULL,
    created_at   TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS web_search_config (
    id                    INTEGER PRIMARY KEY DEFAULT 1,
    enabled               INTEGER DEFAULT 1,
    search_provider       TEXT DEFAULT 'duckduckgo',
    api_key               TEXT DEFAULT '',
    max_results           INTEGER DEFAULT 5,
    heuristic_enabled     INTEGER DEFAULT 1,
    heuristic_sensitivity TEXT DEFAULT 'medium',
    injection_template    TEXT DEFAULT 'Resultados de busca para "{query}":\n\n{results}\n\n--- Use essas informações para responder a pergunta do usuário.'
);

CREATE TABLE IF NOT EXISTS web_search_log (
    id             TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL,
    message_id     TEXT,
    query          TEXT NOT NULL,
    trigger_type   TEXT NOT NULL,
    results_count  INTEGER,
    user_id        TEXT,
    created_at     TEXT DEFAULT (datetime('now'))
);

-- =========================================================
-- IMAGE GENERATION MODULE (especializado, fora do chat selector)
-- =========================================================

CREATE TABLE IF NOT EXISTS image_models (
    id            TEXT PRIMARY KEY,
    provider_id   TEXT NOT NULL,
    name          TEXT NOT NULL,
    display_name  TEXT NOT NULL,
    notes         TEXT,
    enabled       INTEGER DEFAULT 1
);

CREATE TABLE IF NOT EXISTS image_gen_config (
    id                  INTEGER PRIMARY KEY DEFAULT 1,
    enabled             INTEGER DEFAULT 0,
    auto_detect         INTEGER DEFAULT 1,
    provider_id         TEXT,
    model_id            TEXT,
    steps               INTEGER DEFAULT 4,
    width               INTEGER DEFAULT 1024,
    height              INTEGER DEFAULT 1024,
    daily_cap_per_user  INTEGER DEFAULT 20
);

CREATE TABLE IF NOT EXISTS image_gen_tasks (
    id               TEXT PRIMARY KEY,
    conversation_id  TEXT NOT NULL,
    user_id          TEXT NOT NULL,
    message_id       TEXT NOT NULL,
    prompt           TEXT NOT NULL,
    status           TEXT NOT NULL,
    model_id         TEXT,
    error_message    TEXT,
    created_at       TEXT DEFAULT (datetime('now')),
    started_at       TEXT,
    completed_at     TEXT,
    attachment_id    TEXT
);

-- =========================================================
-- RANKING & FAILOVER TABLES (Fase 1)
-- =========================================================

CREATE TABLE IF NOT EXISTS model_families (
    id            TEXT PRIMARY KEY,       -- 'deepseek-r1', 'llama-3.3-70b'
    display_name  TEXT NOT NULL,          -- 'DeepSeek R1'
    description   TEXT
);

CREATE TABLE IF NOT EXISTS model_family_members (
    id              TEXT PRIMARY KEY,
    family_id       TEXT NOT NULL REFERENCES model_families(id) ON DELETE CASCADE,
    model_id        TEXT NOT NULL REFERENCES models(id) ON DELETE CASCADE,
    fallback_order  INTEGER NOT NULL,     -- 1 = prioridade, 2 = primeiro fallback, etc.
    UNIQUE(family_id, model_id)
);
CREATE INDEX IF NOT EXISTS idx_family_members_family ON model_family_members(family_id, fallback_order);

CREATE TABLE IF NOT EXISTS model_rankings (
    model_id           TEXT PRIMARY KEY REFERENCES models(id) ON DELETE CASCADE,
    quality_score      REAL DEFAULT 0,    -- normalizado 0-100, de llm-stats / curadoria
    popularity_rank    INTEGER,           -- posição no OpenRouter Rankings (1 = mais popular)
    nexuslocal_score   REAL DEFAULT 0,    -- combinado (calculado por scorer.py)
    source             TEXT DEFAULT 'manual',  -- 'manual' | 'openrouter' | 'llm-stats' | 'hybrid'
    updated_at         TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS model_quota_status (
    model_id            TEXT PRIMARY KEY REFERENCES models(id) ON DELETE CASCADE,
    status              TEXT DEFAULT 'available',  -- 'available' | 'degraded' | 'exhausted'
    consecutive_errors  INTEGER DEFAULT 0,
    exhausted_at        TEXT,
    estimated_reset_at  TEXT,             -- estimativa de quando volta (Retry-After ou heurística)
    last_error_message  TEXT
);

CREATE TABLE IF NOT EXISTS model_usage_log (
    id                     TEXT PRIMARY KEY,
    model_id               TEXT NOT NULL,
    provider_id            TEXT NOT NULL,
    conversation_id        TEXT,
    user_id                TEXT,          -- rastreia por usuário (JWT já implementado)
    tokens_est             INTEGER DEFAULT 0,
    was_fallback           INTEGER DEFAULT 0,  -- 1 se foi failover automático
    fallback_from_model_id TEXT,
    fallback_reason        TEXT,          -- 'rate_limit' | 'error' | 'manual'
    was_auto_routed        INTEGER DEFAULT 0,  -- 1 se foi roteado automaticamente
    route_intent           TEXT,               -- 'code_engineering', 'trivial_quick', etc.
    route_confidence       REAL,               -- 0.0 a 1.0
    route_latency_ms       REAL,               -- Latência do classificador (< 2.0ms)
    route_policy           TEXT,               -- 'economical_free', 'balanced_smart', 'max_performance'
    turn_id                TEXT,
    created_at             TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_usage_model ON model_usage_log(model_id, created_at);
CREATE INDEX IF NOT EXISTS idx_usage_user  ON model_usage_log(user_id, created_at);

CREATE TABLE IF NOT EXISTS free_model_registry (
    id              TEXT PRIMARY KEY,
    source          TEXT NOT NULL,            -- 'mnfst' | 'cheahjs' | 'manual'
    provider_name   TEXT NOT NULL,             -- nome como aparece na fonte (ex: "Groq")
    model_id_raw    TEXT NOT NULL,             -- id como aparece na fonte (ex: "llama-3.3-70b-versatile")
    context_raw     TEXT,                      -- string bruta, ex: "131K"
    max_output_raw  TEXT,
    modality        TEXT,
    rate_limit_raw  TEXT,                      -- string bruta, ex: "30 RPM, 14,400 RPD"
    rpm             INTEGER,                   -- parseado
    rpd             INTEGER,                   -- parseado
    tpm             INTEGER,
    tpd             INTEGER,
    rps             INTEGER,
    parse_confidence TEXT DEFAULT 'high',       -- 'high' | 'low' | 'unparseable'
    base_url        TEXT,
    last_synced_at  TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_registry_provider ON free_model_registry(provider_name, model_id_raw);

CREATE TABLE IF NOT EXISTS user_memory (
    id             TEXT PRIMARY KEY,
    user_id        TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    category       TEXT NOT NULL,
    fact           TEXT NOT NULL,
    fact_key       TEXT,
    scope          TEXT DEFAULT 'global',
    project_id     TEXT REFERENCES projects(id) ON DELETE SET NULL,
    scope_verified INTEGER DEFAULT 0,
    is_active      INTEGER DEFAULT 1,
    is_pinned      INTEGER DEFAULT 0,
    status         TEXT DEFAULT 'active' CHECK(status IN ('active', 'merged', 'superseded', 'archived')),
    superseded_by_id TEXT REFERENCES user_memory(id) ON DELETE SET NULL,
    source_dream_id TEXT REFERENCES dream_logs(id) ON DELETE SET NULL,
    consolidated_at TEXT DEFAULT NULL,
    version        INTEGER DEFAULT 1,
    source_conv_id TEXT REFERENCES conversations(id) ON DELETE SET NULL,
    confidence     REAL DEFAULT 1.0,
    embedding      BLOB,
    created_at     TEXT DEFAULT (datetime('now')),
    updated_at     TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_user_memory_user ON user_memory(user_id);
CREATE INDEX IF NOT EXISTS idx_user_memory_key ON user_memory(user_id, fact_key) WHERE is_active = 1;

-- FTS5 full-text search index for user_memory
CREATE VIRTUAL TABLE IF NOT EXISTS user_memory_fts USING fts5(
    fact,
    category,
    tokenize='unicode61 remove_diacritics 1',
    content='user_memory',
    content_rowid='rowid'
);
CREATE TRIGGER IF NOT EXISTS user_memory_fts_ai AFTER INSERT ON user_memory BEGIN
    INSERT INTO user_memory_fts(rowid, fact, category) VALUES (new.rowid, new.fact, new.category);
END;
CREATE TRIGGER IF NOT EXISTS user_memory_fts_du AFTER UPDATE ON user_memory BEGIN
    UPDATE user_memory_fts SET fact=new.fact, category=new.category WHERE rowid=old.rowid;
END;
CREATE TRIGGER IF NOT EXISTS user_memory_fts_del AFTER DELETE ON user_memory BEGIN
    DELETE FROM user_memory_fts WHERE rowid=old.rowid;
END;

CREATE TABLE IF NOT EXISTS memory_snapshots (
    id             TEXT PRIMARY KEY,
    user_id        TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    trigger_type   TEXT NOT NULL,
    facts_count    INTEGER NOT NULL,
    snapshot_json  TEXT NOT NULL,
    snapshot_hash  TEXT NOT NULL,
    is_compressed  INTEGER DEFAULT 0,
    created_at     TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_snapshots_user ON memory_snapshots(user_id, created_at DESC);

CREATE TABLE IF NOT EXISTS dream_logs (
    id                 TEXT PRIMARY KEY,
    user_id            TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    snapshot_id        TEXT REFERENCES memory_snapshots(id) ON DELETE SET NULL,
    provider_id        TEXT NOT NULL,
    model_id           TEXT NOT NULL,
    facts_before       INTEGER NOT NULL,
    facts_after        INTEGER NOT NULL,
    facts_merged       INTEGER NOT NULL,
    facts_superseded   INTEGER NOT NULL,
    facts_created      INTEGER NOT NULL,
    facts_total_active INTEGER NOT NULL,
    duration_ms        INTEGER NOT NULL,
    status             TEXT NOT NULL DEFAULT 'pending',
    summary_notes      TEXT,
    error_message      TEXT,
    interrupted_fixed  INTEGER DEFAULT 0,
    created_at         TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_dream_logs_user ON dream_logs(user_id, created_at DESC);

CREATE TABLE IF NOT EXISTS dream_breaker_state (
    user_id              TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    opened_at            TEXT,
    probe_until          TEXT,
    generation           INTEGER NOT NULL DEFAULT 0,
    updated_at           TEXT
);

-- =========================================================
-- PROJECTS MODULE (persistent context workspaces + RAG)
-- =========================================================

CREATE TABLE IF NOT EXISTS projects (
    id                   TEXT PRIMARY KEY,
    user_id              TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name                 TEXT NOT NULL,
    description          TEXT DEFAULT '',
    instructions         TEXT DEFAULT '',
    model_default        TEXT,
    is_favorite          INTEGER DEFAULT 0,
    archived             INTEGER DEFAULT 0,
    retrieval_top_k      INTEGER DEFAULT 6,
    retrieval_threshold  REAL DEFAULT 0.42,
    created_at           TEXT DEFAULT (datetime('now')),
    updated_at           TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_projects_user ON projects(user_id, updated_at);

CREATE TABLE IF NOT EXISTS project_files (
    id              TEXT PRIMARY KEY,
    project_id      TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    filename        TEXT NOT NULL,
    mime_type       TEXT,
    raw_path        TEXT,
    extracted_text  TEXT,
    size_bytes      INTEGER DEFAULT 0,
    file_size       INTEGER DEFAULT 0,
    file_hash       TEXT,
    token_count     INTEGER DEFAULT 0,
    index_status    TEXT DEFAULT 'pending',  -- pending | indexing | ready | error
    index_error     TEXT,
    indexed_at      TEXT,
    created_at      TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_project_files_project ON project_files(project_id);

CREATE TABLE IF NOT EXISTS file_chunks (
    id               TEXT PRIMARY KEY,
    project_file_id  TEXT NOT NULL REFERENCES project_files(id) ON DELETE CASCADE,
    chunk_text       TEXT NOT NULL,
    chunk_index      INTEGER NOT NULL,
    embedding        BLOB
);
CREATE INDEX IF NOT EXISTS idx_file_chunks_file ON file_chunks(project_file_id);

CREATE TABLE IF NOT EXISTS chat_chunks (
    id               TEXT PRIMARY KEY,
    chat_session_id  TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    project_id       TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    chunk_text       TEXT NOT NULL,
    role             TEXT DEFAULT 'turn',
    embedding        BLOB,
    created_at       TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_chat_chunks_project ON chat_chunks(project_id, created_at);
CREATE INDEX IF NOT EXISTS idx_chat_chunks_session ON chat_chunks(chat_session_id);

CREATE TABLE IF NOT EXISTS project_memory (
    id                   TEXT PRIMARY KEY,
    project_id           TEXT NOT NULL UNIQUE REFERENCES projects(id) ON DELETE CASCADE,
    summary_text         TEXT DEFAULT '',
    token_count          INTEGER DEFAULT 0,
    last_synthesized_at  TEXT,
    source_chat_ids      TEXT DEFAULT '[]'
);

-- Schema reserved for a future release (no pipeline yet — decision #3)
CREATE TABLE IF NOT EXISTS global_memory (
    id                   TEXT PRIMARY KEY,
    user_id              TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    summary_text         TEXT DEFAULT '',
    last_synthesized_at  TEXT
);
CREATE INDEX IF NOT EXISTS idx_global_memory_user ON global_memory(user_id);
"""

DEFAULT_PROVIDERS = [
    {
        "id": "groq",
        "name": "Groq",
        "base_url": "https://api.groq.com/openai/v1",
        "is_free": 1,
        "models": [
            ("groq/openai/gpt-oss-120b", "openai/gpt-oss-120b", "GPT OSS 120B", 131072),
            ("groq/openai/gpt-oss-20b", "openai/gpt-oss-20b", "GPT OSS 20B", 131072),
            ("groq/qwen/qwen3.8-27b", "qwen/qwen3.8-27b", "Qwen 3.8 27B", 131072),
        ],
    },
    {
        "id": "openrouter",
        "name": "OpenRouter",
        "base_url": "https://openrouter.ai/api/v1",
        "is_free": 1,
        "models": [
            ("openrouter/google/gemma-4-31b-it:free", "google/gemma-4-31b-it:free", "Gemma 4 31B (Free)", 262144),
            ("openrouter/google/gemma-4-26b-a4b-it:free", "google/gemma-4-26b-a4b-it:free", "Gemma 4 26B (Free)", 262144),
            ("openrouter/nvidia/nemotron-3-ultra-550b-a55b:free", "nvidia/nemotron-3-ultra-550b-a55b:free", "Nemotron 3 Ultra 550B (Free)", 131072),
            ("openrouter/openai/gpt-oss-120b:free", "openai/gpt-oss-120b:free", "GPT OSS 120B (Free)", 131072),
            ("openrouter/liquid/lfm-2.5-2.6b:free", "liquid/lfm-2.5-2.6b:free", "LFM 2.5 2.6B (Free)", 32768),
            ("openrouter/cohere/north-mini-code:free", "cohere/north-mini-code:free", "North Mini Code (Free)", 32768),
        ],
    },
    {
        "id": "gemini",
        "name": "Google Gemini",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "is_free": 1,
        "models": [
            ("gemini/gemini-3.8-flash", "gemini-3.8-flash", "Gemini 3.8 Flash", 1048576),
            ("gemini/gemini-3.5-flash", "gemini-3.5-flash", "Gemini 3.5 Flash", 1048576),
            ("gemini/gemini-3.5-flash-lite", "gemini-3.5-flash-lite", "Gemini 3.5 Flash Lite", 1048576),
            ("gemini/gemma-4-31b-it", "gemma-4-31b-it", "Gemma 4 31B", 262144),
        ],
    },
    {
        "id": "cerebras",
        "name": "Cerebras",
        "base_url": "https://api.cerebras.ai/v1",
        "is_free": 0,
        "models": [
            ("cerebras/gpt-oss-120b", "gpt-oss-120b", "GPT OSS 120B (Cerebras)", 131072),
            ("cerebras/qwen-3.8-27b", "qwen-3.8-27b", "Qwen 3.8 27B (Cerebras)", 131072),
        ],
    },
    {
        "id": "zai",
        "name": "z.ai",
        "base_url": "https://api.z.ai/v1",
        "is_free": 1,
        "models": [
            ("zai/z-coder", "z-coder", "z-coder", 128000),
            ("zai/z-chat", "z-chat", "z-chat", 128000),
        ],
    },
    {
        "id": "ollama",
        "name": "Ollama",
        "base_url": "https://ollama.com/v1",
        "is_free": 1,
        "models": [
            ("ollama/llama3", "llama3", "Llama 3 (Ollama)", 8192),
            ("ollama/mistral", "mistral", "Mistral (Ollama)", 32768),
            ("ollama/qwen2.5", "qwen2.5", "Qwen 2.5 (Ollama)", 32768),
        ],
    },
    {
        "id": "huggingface",
        "name": "Hugging Face",
        "base_url": "https://router.huggingface.co/v1",
        "is_free": 0,
        "models": [
            ("huggingface/llama-3.3-70b", "meta-llama/Llama-3.3-70B-Instruct", "Llama 3.3 70B (HuggingFace)", 128000),
            ("huggingface/qwen-2.5-coder", "Qwen/Qwen2.5-Coder-32B-Instruct", "Qwen 2.5 Coder 32B (HuggingFace)", 131072),
        ],
    },
    {
        "id": "cloudflare",
        "name": "Cloudflare",
        "base_url": "https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/v1",
        "is_free": 1,
        "models": [
            ("cloudflare/llama-3.3-70b-fast", "@cf/meta/llama-3.3-70b-instruct-fp8-fast", "Llama 3.3 70B FP8 (Fast)", 131072),
            ("cloudflare/llama-3.1-8b-fast", "@cf/meta/llama-3.1-8b-instruct-fast", "Llama 3.1 8B (Fast)", 128000),
            ("cloudflare/llama-3.1-8b-awq", "@cf/meta/llama-3.1-8b-instruct-awq", "Llama 3.1 8B AWQ", 128000),
            ("cloudflare/llama-3.1-8b-fp8", "@cf/meta/llama-3.1-8b-instruct-fp8", "Llama 3.1 8B FP8", 128000),
            ("cloudflare/llama-3.1-70b", "@cf/meta/llama-3.1-70b-instruct", "Llama 3.1 70B", 131072),
            ("cloudflare/qwen-2.5-coder-32b", "@cf/qwen/qwen2.5-coder-32b-instruct", "Qwen 2.5 Coder 32B (Cloudflare)", 32768),
            ("cloudflare/deepseek-r1-distill-qwen-32b", "@cf/deepseek-ai/deepseek-r1-distill-qwen-32b", "DeepSeek R1 Distill Qwen 32B", 131072),
            ("cloudflare/qwq-32b", "@cf/qwen/qwq-32b", "QwQ 32B (Reasoning)", 32768),
            ("cloudflare/qwen3-30b-a3b-fp8", "@cf/qwen/qwen3-30b-a3b-fp8", "Qwen3 30B FP8", 32768),
            ("cloudflare/llama-3.2-1b", "@cf/meta/llama-3.2-1b-instruct", "Llama 3.2 1B", 131072),
            ("cloudflare/llama-3.2-3b", "@cf/meta/llama-3.2-3b-instruct", "Llama 3.2 3B", 131072),
            ("cloudflare/llama-3.2-11b-vision", "@cf/meta/llama-3.2-11b-vision-instruct", "Llama 3.2 11B Vision", 131072),
            ("cloudflare/llama-4-scout-17b-16e", "@cf/meta/llama-4-scout-17b-16e-instruct", "Llama 4 Scout 17B", 131072),
            ("cloudflare/gemma-3-12b", "@cf/google/gemma-3-12b-it", "Gemma 3 12B", 131072),
            ("cloudflare/gemma-4-26b-a4b", "@cf/google/gemma-4-26b-a4b-it", "Gemma 4 26B", 256000),
            ("cloudflare/kimi-k2.7-code", "@cf/moonshotai/kimi-k2.7-code", "Kimi K2.7 Code", 262144),
            ("cloudflare/kimi-k2.6", "@cf/moonshotai/kimi-k2.6", "Kimi K2.6", 262144),
            ("cloudflare/kimi-k2.5", "@cf/moonshotai/kimi-k2.5", "Kimi K2.5", 256000),
            ("cloudflare/glm-4.7-flash", "@cf/zai-org/glm-4.7-flash", "GLM 4.7 Flash", 131072),
            ("cloudflare/glm-5.2", "@cf/zai-org/glm-5.2", "GLM 5.2", 262144),
            ("cloudflare/gpt-oss-120b", "@cf/openai/gpt-oss-120b", "GPT OSS 120B", 131072),
            ("cloudflare/gpt-oss-20b", "@cf/openai/gpt-oss-20b", "GPT OSS 20B", 128000),
            ("cloudflare/nemotron-3-120b-a12b", "@cf/nvidia/nemotron-3-120b-a12b", "Nemotron 3 120B", 256000),
            ("cloudflare/mistral-small-3.1-24b", "@cf/mistralai/mistral-small-3.1-24b-instruct", "Mistral Small 3.1 24B", 131072),
            ("cloudflare/granite-4.0-h-micro", "@cf/ibm-granite/granite-4.0-h-micro", "Granite 4.0 H-Micro", 131072),
            ("cloudflare/gemma-sea-lion-v4-27b", "@cf/aisingapore/gemma-sea-lion-v4-27b-it", "Gemma Sea Lion v4 27B", 128000),
            ("cloudflare/meta-llama-3-8b-hf", "@hf/meta-llama/meta-llama-3-8b-instruct", "Llama 3 8B (HF)", 8192),
            ("cloudflare/mistral-7b-v0.2-hf", "@hf/mistral/mistral-7b-instruct-v0.2", "Mistral 7B v0.2 (HF)", 32768),
            ("cloudflare/gemma-7b-hf", "@hf/google/gemma-7b-it", "Gemma 7B (HF)", 8192),
            ("cloudflare/hermes-2-pro-mistral-7b-hf", "@hf/nousresearch/hermes-2-pro-mistral-7b", "Hermes 2 Pro Mistral 7B (HF)", 32768),
            ("cloudflare/phi-2", "@cf/microsoft/phi-2", "Phi-2 (Cloudflare)", 2048),
            ("cloudflare/sqlcoder-7b-2", "@cf/defog/sqlcoder-7b-2", "SQLCoder 7B", 10000),
            ("cloudflare/llama-2-7b-chat-fp16", "@cf/meta/llama-2-7b-chat-fp16", "Llama 2 7B Chat (FP16)", 4096),
            ("cloudflare/llama-2-7b-chat-int8", "@cf/meta/llama-2-7b-chat-int8", "Llama 2 7B Chat (INT8)", 4096),
            ("cloudflare/mistral-7b-instruct-v0.1", "@cf/mistral/mistral-7b-instruct-v0.1", "Mistral 7B v0.1", 8192),
            ("cloudflare/llama-3-8b", "@cf/meta/llama-3-8b-instruct", "Llama 3 8B (Cloudflare)", 8192),
            ("cloudflare/llama-3-8b-awq", "@cf/meta/llama-3-8b-instruct-awq", "Llama 3 8B AWQ (Cloudflare)", 8192),
            ("cloudflare/llama-3.1-8b", "@cf/meta/llama-3.1-8b-instruct", "Llama 3.1 8B (Cloudflare)", 128000),
        ],
    },
    {
        "id": "nvidia",
        "name": "NVIDIA NIM",
        "base_url": "https://integrate.api.nvidia.com/v1",
        "is_free": 1,
        "models": [
            ("nvidia/llama-3.1-405b", "meta/llama-3.1-405b-instruct", "Llama 3.1 405B", 131072),
            ("nvidia/mistral-nemo", "nv-mistralai/mistral-nemo-12b-instruct", "Mistral Nemo 12B", 128000),
            ("nvidia/nemotron-70b", "nvidia/llama-3.1-nemotron-70b-instruct", "Nemotron 70B", 131072),
        ],
    },
    {
        "id": "sambanova",
        "name": "SambaNova",
        "base_url": "https://api.sambanova.ai/v1",
        "is_free": 0,
        "models": [
            ("sambanova/llama-3.3-70b", "Meta-Llama-3.3-70B-Instruct", "Llama 3.3 70B", 131072),
            ("sambanova/llama-3.2-1b", "Meta-Llama-3.2-1B-Instruct", "Llama 3.2 1B (Fast)", 16384),
        ],
    },
    {
        "id": "siliconflow",
        "name": "SiliconFlow",
        "base_url": "https://api.siliconflow.com/v1",
        "is_free": 1,
        "models": [
            ("siliconflow/deepseek-r1", "deepseek-ai/DeepSeek-R1", "DeepSeek R1", 131072),
            ("siliconflow/deepseek-v3", "deepseek-ai/DeepSeek-V3", "DeepSeek V3", 131072),
            ("siliconflow/qwen-2.5-72b", "Qwen/Qwen2.5-72B-Instruct", "Qwen 2.5 72B", 131072),
            ("siliconflow/qwen-2.5-coder-32b", "Qwen/Qwen2.5-Coder-32B-Instruct", "Qwen 2.5 Coder 32B", 131072),
            ("siliconflow/llama-3.3-70b", "meta-llama/Llama-3.3-70B-Instruct", "Llama 3.3 70B", 131072),
        ],
    },
    {
        "id": "longcat",
        "name": "LongCat",
        "base_url": "https://api.longcat.chat/openai/v1",
        "is_free": 1,
        "models": [
            ("longcat/longcat-2.0", "LongCat-2.0", "LongCat 2.0", 1000000),
        ],
    },
    {
        "id": "freetheai",
        "name": "FreeTheAI",
        "base_url": "https://api.freetheai.org/v1",
        "is_free": 1,
        "models": [
            ("freetheai/fta/kai/kilo-auto/free", "fta/kai/kilo-auto/free", "Kilo Auto (FreeTheAI)", 131072),
            ("freetheai/fta/kai/openrouter/free", "fta/kai/openrouter/free", "OpenRouter (FreeTheAI)", 131072),
            ("freetheai/fta/kai/stepfun/step-3.7-flash:free", "fta/kai/stepfun/step-3.7-flash:free", "Step 3.7 Flash (FreeTheAI)", 131072),
            ("freetheai/fta/ocz/ling-3.1-flash-free", "fta/ocz/ling-3.1-flash-free", "Ling 3.1 Flash (FreeTheAI)", 131072),
            ("freetheai/fta/ocz/longcat-2.5-preview-free", "fta/ocz/longcat-2.5-preview-free", "LongCat 2.5 Preview (FreeTheAI)", 1000000),
            ("freetheai/fta/ocz/mimo-v2.6-flash-free", "fta/ocz/mimo-v2.6-flash-free", "MiMo v2.6 Flash (FreeTheAI)", 131072),
        ],
    },
    {
        "id": "llm7",
        "name": "LLM7.io",
        "base_url": "https://api.llm7.io/v1",
        "is_free": 1,
        "models": [
            ("llm7/gpt-5.5", "gpt-5.5", "GPT-5.5", 1050000),
            ("llm7/gpt-5.4-mini", "gpt-5.4-mini", "GPT-5.4 Mini", 400000),
            ("llm7/deepseek-v4-flash", "deepseek-v4-flash", "DeepSeek V4 Flash", 1000000),
            ("llm7/claude-sonnet-5", "claude-sonnet-5", "Claude Sonnet 5", 1000000),
            ("llm7/codestral-latest", "codestral-latest", "Codestral Latest", 32000),
        ],
    },
    {
        "id": "deepseek",
        "name": "DeepSeek",
        "base_url": "https://api.deepseek.com",
        "is_free": 0,
        "models": [
            ("deepseek/deepseek-chat", "deepseek-chat", "DeepSeek V3", 64000),
            ("deepseek/deepseek-reasoner", "deepseek-reasoner", "DeepSeek R1", 64000),
        ],
    },
    {
        "id": "qwen",
        "name": "Qwen",
        "base_url": "https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
        "is_free": 0,
        "models": [
            ("qwen/qwen-plus", "qwen-plus", "Qwen Plus", 131072),
            ("qwen/qwen-turbo", "qwen-turbo", "Qwen Turbo", 131072),
            ("qwen/qwen-max", "qwen-max", "Qwen Max", 30720),
        ],
    },
    {
        "id": "openai",
        "name": "OpenAI",
        "base_url": "https://api.openai.com/v1",
        "is_free": 0,
        "models": [
            ("openai/gpt-4o", "gpt-4o", "GPT-4o", 128000),
            ("openai/gpt-4o-mini", "gpt-4o-mini", "GPT-4o Mini", 128000),
        ],
    },
    {
        "id": "together",
        "name": "Together AI",
        "base_url": "https://api.together.xyz/v1",
        "is_free": 0,
        "models": [
            ("together/llama-3-70b", "meta-llama/Meta-Llama-3.1-70B-Instruct-Turbo", "Llama 3.1 70B (Together)", 131072),
            ("together/llama-3-8b", "meta-llama/Meta-Llama-3.1-8B-Instruct-Turbo", "Llama 3.1 8B (Together)", 131072),
        ],
    },
    {
        "id": "mistral",
        "name": "Mistral AI",
        "base_url": "https://api.mistral.ai/v1",
        "is_free": 0,
        "models": [
            ("mistral/mistral-large", "mistral-large-latest", "Mistral Large", 128000),
            ("mistral/codestral", "codestral-latest", "Codestral", 32768),
        ],
    },
    {
        "id": "cohere",
        "name": "Cohere",
        "base_url": "https://api.cohere.com/v1",
        "is_free": 0,
        "models": [
            ("cohere/command-r-plus", "command-r-plus", "Command R+", 128000),
            ("cohere/command-r", "command-r", "Command R", 128000),
        ],
    },
    {
        "id": "zenmux",
        "name": "ZenMux",
        "base_url": "https://zenmux.ai/api/v1",
        "is_free": 0,
        "models": [
            ("zenmux/grok-4.5-free", "x-ai/grok-4.5-free", "Grok 4.5 Free", 131072),
            ("zenmux/step-3.7-flash-free", "stepfun/step-3.7-flash-free", "Step 3.7 Flash Free", 131072),
            ("zenmux/glm-4.7-flash-free", "z-ai/glm-4.7-flash-free", "GLM 4.7 Flash Free", 131072),
            ("zenmux/glm-4.6v-flash-free", "z-ai/glm-4.6v-flash-free", "GLM 4.6v Flash Free", 131072),
        ],
    },
    {
        "id": "agnes",
        "name": "Agnes AI",
        "base_url": "https://apihub.agnes-ai.com/v1",
        "is_free": 1,
        "models": [
            ("agnes/agnes-2.5-flash", "agnes-2.5-flash", "Agnes 2.5 Flash", 524288),
            ("agnes/agnes-3.0-flash", "agnes-3.0-flash", "Agnes 3.0 Flash", 524288),
        ],
    },
    {
        "id": "reflection",
        "name": "Reflection AI",
        "base_url": "https://api.reflection.ai/openai/v1",
        "is_free": 0,
        "models": [
            ("reflection/Beam-1.0-501B-A23B", "Beam-1.0-501B-A23B", "Beam 1.0 501B A23B (Reflection)", 262144),
        ],
    },
    {
        "id": "orcarouter",
        "name": "OrcaRouter",
        "base_url": "https://api.orcarouter.ai/v1",
        "is_free": 1,
        "models": [
            ("orcarouter/orcarouter/free", "orcarouter/free", "OrcaRouter Free", 131072),
            ("orcarouter/tencent/hy4-preview-free", "tencent/hy4-preview-free", "Hunyuan 4 Preview Free", 131072),
            ("orcarouter/tencent/hy3-free", "tencent/hy3-free", "Hunyuan 3 Free", 131072),
            ("orcarouter/z-ai/glm-5.3-flash-free", "z-ai/glm-5.3-flash-free", "GLM 5.3 Flash Free", 131072),
            ("orcarouter/deepseek/deepseek-v4-flash-free", "deepseek/deepseek-v4-flash-free", "DeepSeek V4 Flash Free", 131072),
        ],
    },
    {
        "id": "bynara",
        "name": "Bynara",
        "base_url": "https://router.bynara.id/v1",
        "is_free": 1,
        "models": [
            ("bynara/agnes-2.5-flash", "agnes-2.5-flash", "Agnes 2.5 Flash", 512000),
            ("bynara/laguna-s-2.1", "laguna-s-2.1", "Laguna S 2.1", 262000),
            ("bynara/nemotron-3-ultra-free", "nemotron-3-ultra-free", "Nemotron 3 Ultra Free", 1000000),
            ("bynara/nemotron-3.5-lightning-free", "nemotron-3.5-lightning-free", "Nemotron 3.5 Lightning Free", 1000000),
        ],
    },
    # --- InkStone ---
    {
        "id": "inkstone",
        "name": "InkStone",
        "base_url": "https://discovery-api.intern-ai.org.cn/v1",
        "env_key": "INKSTONE_API_KEY",
        "env_fallback": "https://openai.intern-ai.org.cn/v1",
        "is_free": 1,
        "rate_limit": 50,  # 50 RPM generation models (IntlRateLimit)
        "models": [
            ("inkstone/sage-a1-5", "Sage-A1.5", "Sage A1.5", 524288),
            ("inkstone/atria-dawn", "Atria-Dawn", "Atria Dawn", 524288),
            ("inkstone/sage-a1-5-taiyi", "Sage-A1.5-Taiyi", "Sage A1.5 Taiyi", 524288),
            ("inkstone/sage-s2.1-flash", "Sage-S2.1-Flash", "Sage S2.1 Flash", 524288),
            ("inkstone/agents-a1", "Agents-A1", "Agents A1", 262144),
            ("inkstone/intern-s2", "intern-s2", "Intern S2", 262144),
            ("inkstone/qwen3.8-27b", "qwen3.8-27b", "Qwen 3.8 27B", 262144),
            ("inkstone/deepseek-v4.1-flash-1017", "deepseek-v4.1-flash-1017", "Deepseek V4.1 Flash", 1048576),
            ("inkstone/glm-5.3", "glm-5.3", "GLM 5.3", 1048576),
            ("inkstone/kimi-k3.1-pro", "kimi-k3.1-pro", "Kimi K3.1 Pro", 1048576),
        ],
    },
]


async def claim_global_provider_keys(db) -> None:
    """Copia chaves globais para o admin, uma vez. Não sobrescreve chave já pessoal."""
    from backend.providers.registry import is_key_sentinel

    async with db.execute("SELECT value FROM meta WHERE key = 'family_keys_claimed'") as cur:
        claimed = await cur.fetchone()
    already = bool(claimed and claimed[0] == "true")

    await db.execute("UPDATE providers SET share_admin_key = 0")
    await db.execute(
        "INSERT OR REPLACE INTO meta (key, value) VALUES ('share_admin_keys', 'false')"
    )

    if already:
        await db.commit()
        return

    async with db.execute("SELECT id FROM users WHERE role = 'admin'") as cur:
        admins = await cur.fetchall()
    if not admins:
        await db.commit()
        return

    async with db.execute(
        "SELECT id, api_key FROM providers WHERE api_key IS NOT NULL AND TRIM(api_key) != ''"
    ) as cur:
        providers = await cur.fetchall()

    for (admin_id,) in admins:
        for provider_id, raw_key in providers:
            key = (raw_key or "").strip()
            if not key or is_key_sentinel(key):
                continue
            await db.execute(
                """INSERT INTO user_api_keys (user_id, provider_id, api_key)
                   VALUES (?, ?, ?)
                   ON CONFLICT(user_id, provider_id) DO NOTHING""",
                (admin_id, provider_id, key),
            )

    await db.execute(
        "INSERT OR REPLACE INTO meta (key, value) VALUES ('family_keys_claimed', 'true')"
    )
    await db.commit()


async def get_db():
    # Configure the busy wait in sqlite3.connect itself; this avoids a separate
    # PRAGMA round-trip on every request/socket connection.
    # aiosqlite starts its worker before the open completes. Let the worker
    # finish opening so cancellation can close it, even without a handle yet.
    opening = asyncio.ensure_future(aiosqlite.connect(DB_PATH, timeout=10.0))
    try:
        db = await asyncio.shield(opening)
    except asyncio.CancelledError:
        async def close_after_open() -> None:
            try:
                connection = await opening
                await connection.close()
            except Exception:
                logger.warning("Failed to close cancelled SQLite connection", exc_info=True)

        await asyncio.shield(close_after_open())
        raise
    try:
        await db.execute("PRAGMA foreign_keys = ON")
        await db.execute("PRAGMA synchronous = NORMAL")
        await db.execute("PRAGMA cache_size = -64000")
        await db.execute("PRAGMA temp_store = MEMORY")
        return db
    except BaseException:
        try:
            await db.close()
        except Exception:
            pass
        raise


async def init_db():
    # Falha cedo (opt-in via DB_REQUIRE_EXISTING) em vez de recriar um banco
    # vazio: o SQLite criaria o arquivo e o app iniciaria sem os dados reais.
    enforce_existing_database()
    async with aiosqlite.connect(DB_PATH) as db:
        await db.executescript(SCHEMA)
        await db.commit()

        # Migrate old Ollama default base_url if it is still pointing to api.z.ai or localhost:11434
        try:
            await db.execute(
                "UPDATE providers SET base_url = 'https://ollama.com/v1' WHERE id = 'ollama' AND (base_url = 'https://api.z.ai/v1' OR base_url = 'http://localhost:11434')"
            )
            await db.commit()
        except Exception as e:
            logger.error("Error migrating Ollama base_url:", exc_info=e)

        # Incremental migration check for messages.provider
        try:
            await db.execute("SELECT provider FROM messages LIMIT 1")
        except aiosqlite.OperationalError:
            await db.execute("ALTER TABLE messages ADD COLUMN provider TEXT")
            await db.commit()

        # Incremental migration check for messages.fusion_metadata
        try:
            await db.execute("SELECT fusion_metadata FROM messages LIMIT 1")
        except aiosqlite.OperationalError:
            try:
                await db.execute("ALTER TABLE messages ADD COLUMN fusion_metadata TEXT")
                await db.commit()
            except Exception:
                pass

        # Incremental migration check for providers.is_local
        try:
            await db.execute("SELECT is_local FROM providers LIMIT 1")
        except aiosqlite.OperationalError:
            await db.execute("ALTER TABLE providers ADD COLUMN is_local INTEGER DEFAULT 0")
            await db.commit()
            try:
                await db.execute("UPDATE providers SET is_local = 1 WHERE id IN ('ollama', 'lmstudio', 'local')")
                await db.commit()
            except Exception:
                pass


        # Incremental migration check for context_source
        try:
            await db.execute("SELECT context_source FROM models LIMIT 1")
        except aiosqlite.OperationalError:
            await db.execute("ALTER TABLE models ADD COLUMN context_source TEXT DEFAULT 'default'")
            await db.commit()

        # Incremental migration check for conversations.user_id
        try:
            await db.execute("SELECT user_id FROM conversations LIMIT 1")
        except aiosqlite.OperationalError:
            await db.execute("ALTER TABLE conversations ADD COLUMN user_id TEXT REFERENCES users(id) ON DELETE CASCADE")
            await db.commit()
        try:
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_conversations_user_updated ON conversations(user_id, updated_at DESC)"
            )
            await db.commit()
        except Exception:
            pass

        # Incremental migration checks for users columns (email, phone, role)
        for col, col_type in [("email", "TEXT"), ("phone", "TEXT"), ("role", "TEXT DEFAULT 'user'")]:
            try:
                await db.execute(f"SELECT {col} FROM users LIMIT 1")
            except aiosqlite.OperationalError:
                await db.execute(f"ALTER TABLE users ADD COLUMN {col} {col_type}")
                await db.commit()

        # Incremental migration: Intelligent UI (nexus-ui/1 visual blocks)
        try:
            await db.execute("SELECT payload FROM message_ui_blocks LIMIT 1")
        except aiosqlite.OperationalError:
            await db.execute("""
                CREATE TABLE IF NOT EXISTS message_ui_blocks (
                    message_id TEXT PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
                    payload    TEXT NOT NULL,
                    source     TEXT NOT NULL CHECK(source IN ('host', 'model')),
                    created_at TEXT DEFAULT (datetime('now'))
                )
            """)
            await db.commit()

        # Incremental migration: Intelligent UI runtime config (painel admin > .env).
        # Sem linha inicial: enquanto ninguém salvar no painel, o .env continua valendo.
        try:
            await db.execute("SELECT enabled FROM intelligent_ui_config LIMIT 1")
        except aiosqlite.OperationalError:
            await db.execute("""
                CREATE TABLE IF NOT EXISTS intelligent_ui_config (
                    id                 INTEGER PRIMARY KEY CHECK (id = 1),
                    enabled            INTEGER NOT NULL DEFAULT 0,
                    image_hosts        TEXT    NOT NULL DEFAULT '',
                    allow_private_http INTEGER NOT NULL DEFAULT 0,
                    updated_at         TEXT    DEFAULT (datetime('now'))
                )
            """)
            await db.commit()

        # Optional env-driven bootstrap admin promotion.
        bootstrap_admin = os.getenv("BOOTSTRAP_ADMIN_USERNAME", "").strip().lower()
        if bootstrap_admin:
            await db.execute(
                "UPDATE users SET role = 'admin' WHERE LOWER(username) = ?",
                (bootstrap_admin,),
            )
            await db.commit()

        # Ensure at least one admin exists when users are present.
        async with db.execute("SELECT COUNT(id) FROM users WHERE role = 'admin'") as cur:
            row = await cur.fetchone()
            admin_count = row[0] if row else 0

        if admin_count == 0:
            async with db.execute("SELECT id FROM users ORDER BY created_at ASC LIMIT 1") as cur:
                user_row = await cur.fetchone()
            if user_row:
                await db.execute("UPDATE users SET role = 'admin' WHERE id = ?", (user_row[0],))
                await db.commit()

        # Tabelas de preferências de provedores e modelos por usuário
        try:
            await db.execute("""
                CREATE TABLE IF NOT EXISTS user_provider_settings (
                    user_id     TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    provider_id TEXT NOT NULL REFERENCES providers(id) ON DELETE CASCADE,
                    enabled     INTEGER NOT NULL DEFAULT 1,
                    PRIMARY KEY (user_id, provider_id)
                )
            """)
            await db.execute("""
                CREATE TABLE IF NOT EXISTS user_model_settings (
                    user_id     TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    model_id    TEXT NOT NULL REFERENCES models(id) ON DELETE CASCADE,
                    enabled     INTEGER NOT NULL DEFAULT 1,
                    PRIMARY KEY (user_id, model_id)
                )
            """)
            await db.commit()
        except Exception as e:
            logger.warning(f"user provider/model settings migration warning: {e}")

        # Incremental migration check for artifact_group_id
        try:
            await db.execute("SELECT artifact_group_id FROM artifacts LIMIT 1")
        except aiosqlite.OperationalError:
            await db.execute("ALTER TABLE artifacts ADD COLUMN artifact_group_id TEXT")
            # Retroativamente atribui group_id único a cada artifact existente
            # (cada um vira seu próprio grupo, pois não conseguimos inferir agrupamentos passados)
            import uuid as _uuid
            async with db.execute("SELECT id FROM artifacts WHERE artifact_group_id IS NULL") as _cur:
                rows = await _cur.fetchall()
            for (aid,) in rows:
                await db.execute(
                    "UPDATE artifacts SET artifact_group_id = ? WHERE id = ?",
                    (str(_uuid.uuid4()), aid)
                )
            await db.commit()
            # Cria o índice agora que a coluna existe
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_artifacts_group ON artifacts(artifact_group_id)"
            )
            await db.commit()

        # Incremental migration checks for conversations is_favorite and favorited_at
        try:
            await db.execute("SELECT is_favorite FROM conversations LIMIT 1")
        except aiosqlite.OperationalError:
            await db.execute("ALTER TABLE conversations ADD COLUMN is_favorite INTEGER DEFAULT 0")
            await db.commit()

        try:
            await db.execute("SELECT favorited_at FROM conversations LIMIT 1")
        except aiosqlite.OperationalError:
            await db.execute("ALTER TABLE conversations ADD COLUMN favorited_at TEXT DEFAULT NULL")
            await db.commit()

        try:
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_conversations_user_favorite "
                "ON conversations(user_id, is_favorite, favorited_at DESC) WHERE is_favorite = 1"
            )
            await db.commit()
        except Exception:
            pass

        # Incremental migration checks for artifacts columns (visibility, view_count, thumbnail)
        for col, col_type in [("visibility", "TEXT DEFAULT 'Privado'"), ("view_count", "INTEGER DEFAULT 0"), ("thumbnail", "TEXT DEFAULT NULL")]:
            try:
                await db.execute(f"SELECT {col} FROM artifacts LIMIT 1")
            except aiosqlite.OperationalError:
                await db.execute(f"ALTER TABLE artifacts ADD COLUMN {col} {col_type}")
                await db.commit()

        # Incremental migration check for models.supports_vision
        try:
            await db.execute("SELECT supports_vision FROM models LIMIT 1")
        except aiosqlite.OperationalError:
            await db.execute("ALTER TABLE models ADD COLUMN supports_vision INTEGER DEFAULT 0")
            await db.commit()

        # Incremental migration: attachments.user_id (dono do upload).
        # Sem esta coluna não havia como verificar quem enviou um anexo ainda
        # "unsent" — qualquer usuário conseguia reivindicar o att_* de outro.
        try:
            await db.execute("SELECT user_id FROM attachments LIMIT 1")
        except aiosqlite.OperationalError:
            await db.execute("ALTER TABLE attachments ADD COLUMN user_id TEXT")
            await db.commit()
            # Backfill: anexos já vinculados a mensagens herdam o dono da conversa.
            try:
                await db.execute(
                    """UPDATE attachments
                       SET user_id = (
                           SELECT c.user_id FROM messages m
                           JOIN conversations c ON c.id = m.conversation_id
                           WHERE m.id = attachments.message_id
                       )
                       WHERE user_id IS NULL AND message_id IS NOT NULL"""
                )
                await db.commit()
            except Exception as e:
                logger.warning("Backfill de attachments.user_id falhou (não crítico):", exc_info=e)
        try:
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_attachments_user_unsent ON attachments(user_id) WHERE message_id IS NULL"
            )
            await db.commit()
        except Exception:
            pass

        # Incremental migration check for models reasoning controls (Fase 2)
        for col, col_def in [
            ("reasoning_control", "TEXT DEFAULT 'none'"),
            ("reasoning_levels", "TEXT"),
            ("reasoning_default", "TEXT"),
            ("reasoning_control_source", "TEXT DEFAULT 'unset'"),
        ]:
            try:
                await db.execute(f"SELECT {col} FROM models LIMIT 1")
            except (aiosqlite.OperationalError, sqlite3.OperationalError):
                await db.execute(f"ALTER TABLE models ADD COLUMN {col} {col_def}")
                await db.commit()

        try:
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_models_reasoning_control ON models(reasoning_control)"
            )
            await db.commit()
        except (aiosqlite.OperationalError, sqlite3.OperationalError):
            pass

        # Per-provider admin key sharing (individualize share_admin_keys)
        try:
            await db.execute("SELECT share_admin_key FROM providers LIMIT 1")
        except aiosqlite.OperationalError:
            await db.execute(
                "ALTER TABLE providers ADD COLUMN share_admin_key INTEGER DEFAULT 0"
            )
            await db.commit()
            # Seed from global meta: if global share was on, enable all providers
            try:
                async with db.execute(
                    "SELECT value FROM meta WHERE key = 'share_admin_keys'"
                ) as cur:
                    row = await cur.fetchone()
                if row and row[0] == "true":
                    await db.execute("UPDATE providers SET share_admin_key = 1")
                    await db.commit()
            except Exception as e:
                logger.info("[database migration] share_admin_key seed: %s", e)

        # Private per-user custom OpenAI-compatible providers
        try:
            await db.execute("SELECT owner_user_id FROM providers LIMIT 1")
        except aiosqlite.OperationalError:
            await db.execute("ALTER TABLE providers ADD COLUMN owner_user_id TEXT DEFAULT NULL")
            await db.commit()

        try:
            await db.execute("SELECT is_custom FROM providers LIMIT 1")
        except aiosqlite.OperationalError:
            await db.execute("ALTER TABLE providers ADD COLUMN is_custom INTEGER DEFAULT 0")
            await db.commit()

        try:
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_providers_owner ON providers(owner_user_id)"
            )
            await db.commit()
        except (aiosqlite.OperationalError, sqlite3.OperationalError):
            pass

        # Incremental migration check for messages.relay_used / relay_model
        try:
            await db.execute("SELECT relay_used FROM messages LIMIT 1")
        except aiosqlite.OperationalError:
            await db.execute("ALTER TABLE messages ADD COLUMN relay_used INTEGER DEFAULT 0")
            await db.execute("ALTER TABLE messages ADD COLUMN relay_model TEXT")
            await db.commit()

        # Incremental migration check for messages.web_search_used / web_search_query / web_search_sources
        try:
            await db.execute("SELECT web_search_used FROM messages LIMIT 1")
        except aiosqlite.OperationalError:
            await db.execute("ALTER TABLE messages ADD COLUMN web_search_used INTEGER DEFAULT 0")
            await db.execute("ALTER TABLE messages ADD COLUMN web_search_query TEXT")
            await db.execute("ALTER TABLE messages ADD COLUMN web_search_sources TEXT")
            await db.commit()

        try:
            await db.execute("SELECT process_steps FROM messages LIMIT 1")
        except aiosqlite.OperationalError:
            await db.execute("ALTER TABLE messages ADD COLUMN process_steps TEXT")
            await db.commit()

        try:
            await db.execute("SELECT process_duration_ms FROM messages LIMIT 1")
        except aiosqlite.OperationalError:
            await db.execute("ALTER TABLE messages ADD COLUMN process_duration_ms INTEGER DEFAULT NULL")
            await db.commit()

        # Incremental migration check for fusion_config.grounding_enabled
        try:
            await db.execute("SELECT grounding_enabled FROM fusion_config LIMIT 1")
        except aiosqlite.OperationalError:
            await db.execute("ALTER TABLE fusion_config ADD COLUMN grounding_enabled INTEGER DEFAULT 1")
            await db.commit()

        # Incremental migration check for web_search_log.user_id
        try:
            await db.execute("SELECT user_id FROM web_search_log LIMIT 1")
        except aiosqlite.OperationalError:
            await db.execute("ALTER TABLE web_search_log ADD COLUMN user_id TEXT")
            await db.commit()

        # Migração do prompt do juiz antigo para NULL (ativando o fallback do novo prompt completo)
        try:
            old_prompt_prefix = "Você é o Agente Juiz e Consolidador do NexusLocal.\n\nAbaixo estão as respostas de diferentes%"
            await db.execute(
                "UPDATE fusion_config SET judge_system_prompt = NULL WHERE judge_system_prompt LIKE ?",
                (old_prompt_prefix,)
            )
            await db.commit()
        except Exception as e:
            logger.error("[database migration] erro ao migrar prompt do juiz:", exc_info=e)

        # Incremental migrations: Projects schema enhancement (F1)
        for col, col_def in [
            ("file_hash", "TEXT"),
            ("file_size", "INTEGER DEFAULT 0"),
            ("token_count", "INTEGER DEFAULT 0"),
        ]:
            try:
                await db.execute(f"SELECT {col} FROM project_files LIMIT 1")
            except aiosqlite.OperationalError:
                await db.execute(f"ALTER TABLE project_files ADD COLUMN {col} {col_def}")
                await db.commit()

        try:
            await db.execute("SELECT token_count FROM project_memory LIMIT 1")
        except aiosqlite.OperationalError:
            await db.execute("ALTER TABLE project_memory ADD COLUMN token_count INTEGER DEFAULT 0")
            await db.commit()

        try:
            await db.execute("SELECT description FROM projects LIMIT 1")
        except aiosqlite.OperationalError:
            await db.execute("ALTER TABLE projects ADD COLUMN description TEXT DEFAULT ''")
            await db.commit()

        # Indexes for incremental columns (must be after column migrations)
        try:
            await db.execute("CREATE INDEX IF NOT EXISTS idx_project_files_hash ON project_files(project_id, file_hash)")
            await db.commit()
        except Exception:
            pass

        # Backfill file_size and token_count for existing project_files
        try:
            await db.execute(
                """UPDATE project_files 
                   SET file_size = size_bytes 
                   WHERE (file_size IS NULL OR file_size = 0) AND size_bytes > 0"""
            )
            await db.execute(
                """UPDATE project_files 
                   SET token_count = MAX(1, LENGTH(extracted_text) / 4) 
                   WHERE (token_count IS NULL OR token_count = 0) 
                     AND extracted_text IS NOT NULL AND LENGTH(extracted_text) > 0"""
            )
            await db.commit()
        except Exception as e:
            logger.warning("[database migration] backfill project_files warning: %s", e)

        # Load context registry
        registry_path = Path(__file__).parent / "data" / "context_registry.json"
        registry_data = {}
        if registry_path.exists():
            try:
                with open(registry_path, "r", encoding="utf-8") as f:
                    registry_data = json.load(f)
            except Exception as e:
                logger.error("Error loading context registry:", exc_info=e)

        registry_models = registry_data.get("models", {})

        for prov in DEFAULT_PROVIDERS:
            # Resolve api_key from env var (e.g. SILICONFLOW_API_KEY) or leave empty
            env_key_name = f"{prov['id'].upper().replace('-', '_')}_API_KEY"
            resolved_api_key = os.getenv(env_key_name, "")
            # Resolve Cloudflare account_id placeholder in base_url from env
            resolved_base_url = prov["base_url"]
            if "{account_id}" in resolved_base_url:
                cf_account_id = os.getenv("CLOUDFLARE_ACCOUNT_ID", "")
                if cf_account_id:
                    resolved_base_url = resolved_base_url.replace("{account_id}", cf_account_id)
            await db.execute(
                """INSERT INTO providers (id, name, base_url, api_key, is_free) VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET 
                       name=excluded.name, 
                       base_url=excluded.base_url,
                       api_key=CASE WHEN providers.api_key IS NULL OR providers.api_key = '' OR providers.api_key IN ('free', 'env') THEN excluded.api_key ELSE providers.api_key END,
                       is_free=excluded.is_free""",
                (prov["id"], prov["name"], resolved_base_url, resolved_api_key, prov["is_free"]),
            )
            for model_id, model_name, display_name, ctx in prov["models"]:
                reg_info = registry_models.get(model_name)
                final_ctx = reg_info["context_length"] if reg_info else ctx
                final_source = 'registry' if reg_info else 'default'

                is_prov_free = 1 if prov.get("id") in ("agnes", "llm7", "freetheai", "orcarouter", "bynara", "inkstone") else 0
                await db.execute(
                    """INSERT INTO models (id, provider_id, name, display_name, context_length, context_source, confirmed_free)
                       VALUES (?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(id) DO UPDATE SET 
                           name=excluded.name, 
                           display_name=excluded.display_name,
                           confirmed_free=CASE WHEN excluded.confirmed_free = 1 THEN 1 ELSE models.confirmed_free END,
                           context_length=CASE WHEN models.id IN (SELECT model_id FROM model_overrides) THEN models.context_length ELSE excluded.context_length END,
                           context_source=CASE WHEN models.id IN (SELECT model_id FROM model_overrides) THEN 'user' ELSE excluded.context_source END""",
                    (model_id, prov["id"], model_name, display_name, final_ctx, final_source, is_prov_free),
                )
        await db.commit()

        # Limpeza defensiva de eventual resquício legado de `atria` / `custom:atria`
        # (provedor antigo, site offline). O provedor e os modelos legados são
        # eliminados; o modelo Atria-Dawn nova família é mantido via inkstone.
        try:
            await db.execute(
                "DELETE FROM models WHERE LOWER(name) = 'atria-dawn-preview' OR provider_id IN ('atria', 'custom:atria', 'custom:custom:atria')"
            )
            await db.commit()
            await db.execute(
                "DELETE FROM providers WHERE id IN ('atria', 'custom:atria', 'custom:custom:atria')"
            )
            await db.commit()
        except Exception as e:
            # Legado já removido: sem intercorrência (não é crítico — a geração
            # do provedor inkstone segue o fluxo a seguir).
            logger.warning("[database migration] limpeza defensiva de legado atria: %s", e)

        # Compare and apply static registry version updates to existing models in database
        registry_version = registry_data.get("version", "unknown")
        db_version = None
        try:
            async with db.execute("SELECT value FROM meta WHERE key = 'registry_version'") as cur:
                row = await cur.fetchone()
                if row:
                    db_version = row[0]
        except Exception:
            pass

        if db_version != registry_version:
            for name, info in registry_models.items():
                await db.execute(
                    """UPDATE models 
                       SET context_length = ?, context_source = 'registry'
                       WHERE name = ? AND id NOT IN (SELECT model_id FROM model_overrides)""",
                    (info["context_length"], name)
                )
            await db.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('registry_version', ?)",
                (registry_version,)
            )
            await db.commit()

        # Default cache settings
        defaults = {
            "enabled": "true",
            "exact_enabled": "true",
            "semantic_enabled": "true",
            "exact_ttl_hours": "168",
            "semantic_ttl_hours": "72",
            "similarity_threshold": "0.92",
        }
        for k, v in defaults.items():
            await db.execute(
                "INSERT OR IGNORE INTO cache_settings (key, value) VALUES (?, ?)", (k, v)
            )
        await db.commit()

        # Default share_admin_keys setting
        await db.execute(
            "INSERT OR IGNORE INTO meta (key, value) VALUES ('share_admin_keys', 'false')"
        )
        await db.commit()

        # Default vision relay configuration
        try:
            async with db.execute("SELECT COUNT(*) FROM vision_relay_config") as cur:
                row = await cur.fetchone()
                count = row[0] if row else 0
            if count == 0:
                await db.execute(
                    """INSERT INTO vision_relay_config (relay_provider_id, relay_model_id, enabled, cache_descriptions)
                       VALUES ('gemini', 'gemini/flash-2.0', 1, 1)"""
                )
                await db.commit()
        except Exception as e:
            logger.error("Error initializing vision relay config:", exc_info=e)

        # Default web search configuration
        try:
            async with db.execute("SELECT COUNT(*) FROM web_search_config") as cur:
                row = await cur.fetchone()
                count = row[0] if row else 0
            if count == 0:
                await db.execute(
                    """INSERT INTO web_search_config (id, enabled, search_provider, api_key, max_results, heuristic_enabled, heuristic_sensitivity)
                       VALUES (1, 1, 'duckduckgo', '', 5, 1, 'medium')"""
                )
                await db.commit()
            else:
                # Migração incremental: web_search_config heuristic_enabled padrão 1
                try:
                    async with db.execute("SELECT heuristic_enabled FROM web_search_config WHERE id = 1") as cur:
                        h_row = await cur.fetchone()
                        if h_row and h_row[0] == 0:
                            await db.execute("UPDATE web_search_config SET heuristic_enabled = 1 WHERE id = 1")
                            await db.commit()
                except Exception as mig_err:
                    logger.debug("Migration heuristic_enabled: %s", mig_err)
        except Exception as e:
            logger.error("Error initializing web search config:", exc_info=e)

        # ── Migração incremental: tabelas de ranking & failover ──────────────
        # model_families — garante coluna 'description' (tabela pode já existir sem ela)
        try:
            await db.execute("SELECT description FROM model_families LIMIT 1")
        except aiosqlite.OperationalError:
            try:
                await db.execute("ALTER TABLE model_families ADD COLUMN description TEXT")
                await db.commit()
            except Exception:
                pass  # tabela nova criada pelo SCHEMA, nada a migrar

        # model_quota_status — garante coluna 'consecutive_errors'
        try:
            await db.execute("SELECT consecutive_errors FROM model_quota_status LIMIT 1")
        except aiosqlite.OperationalError:
            try:
                await db.execute("ALTER TABLE model_quota_status ADD COLUMN consecutive_errors INTEGER DEFAULT 0")
                await db.commit()
            except Exception:
                pass

        # model_usage_log — garante colunas de failover
        for col, col_type in [
            ("was_fallback", "INTEGER DEFAULT 0"),
            ("fallback_from_model_id", "TEXT"),
            ("fallback_reason", "TEXT"),
            ("tokens_est", "INTEGER DEFAULT 0"),
            ("was_auto_routed", "INTEGER DEFAULT 0"),
            ("route_intent", "TEXT"),
            ("route_confidence", "REAL"),
            ("route_latency_ms", "REAL"),
            ("route_policy", "TEXT"),
            ("turn_id", "TEXT"),
        ]:
            try:
                await db.execute(f"SELECT {col} FROM model_usage_log LIMIT 1")
            except aiosqlite.OperationalError:
                try:
                    await db.execute(f"ALTER TABLE model_usage_log ADD COLUMN {col} {col_type}")
                    await db.commit()
                except Exception:
                    pass

        try:
            await db.execute("CREATE INDEX IF NOT EXISTS idx_usage_auto ON model_usage_log(was_auto_routed, route_intent)")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_usage_conv ON model_usage_log(conversation_id, was_auto_routed, created_at DESC)")
            await db.commit()
        except Exception:
            pass

        # Smart router default policy
        try:
            await db.execute(
                "INSERT OR IGNORE INTO meta (key, value) VALUES ('router_policy', 'balanced_smart')"
            )
            await db.commit()
        except Exception:
            pass

        # model_quota_status — colunas do registry de cotas free
        for col, col_type in [
            ("known_rpm", "INTEGER"),
            ("known_rpd", "INTEGER"),
            ("known_tpm", "INTEGER"),
            ("known_tpd", "INTEGER"),
            ("current_minute_count", "INTEGER DEFAULT 0"),
            ("current_day_count", "INTEGER DEFAULT 0"),
            ("minute_window_reset", "TEXT"),
            ("day_window_reset", "TEXT"),
            ("confirmed_free", "INTEGER DEFAULT 0"),
            ("registry_source", "TEXT"),
            ("breaker_state", "TEXT DEFAULT 'CLOSED'"),
            ("penalty_score", "REAL DEFAULT 0.0"),
            ("half_life_sec", "REAL DEFAULT 300.0"),
            ("last_failure_ts", "REAL DEFAULT 0.0"),
            ("consecutive_failures", "INTEGER DEFAULT 0"),
            ("ewma_ttft_ms", "REAL DEFAULT 1500.0"),
            ("ewma_tps", "REAL DEFAULT 30.0"),
            ("sr_10m", "REAL DEFAULT 1.0"),
            ("sr_1h", "REAL DEFAULT 1.0"),
            ("sr_24h", "REAL DEFAULT 1.0"),
            ("canonical_id", "TEXT"),
        ]:
            try:
                await db.execute(f"SELECT {col} FROM model_quota_status LIMIT 1")
            except aiosqlite.OperationalError:
                try:
                    await db.execute(f"ALTER TABLE model_quota_status ADD COLUMN {col} {col_type}")
                    await db.commit()
                except Exception:
                    pass

        # provider_quarantine — quarentena por credencial/provedor (Escopo 1 da Seção 5.1)
        try:
            await db.execute("""
                CREATE TABLE IF NOT EXISTS provider_quarantine (
                    provider_id        TEXT PRIMARY KEY,
                    quarantined_until  TEXT NOT NULL,
                    reason             TEXT,
                    updated_at         TEXT DEFAULT (datetime('now'))
                )
            """)
            await db.commit()
        except Exception:
            pass


        # models — coluna confirmed_free
        try:
            await db.execute("SELECT confirmed_free FROM models LIMIT 1")
        except aiosqlite.OperationalError:
            try:
                await db.execute("ALTER TABLE models ADD COLUMN confirmed_free INTEGER DEFAULT 0")
                await db.commit()
            except Exception:
                pass

        # Auto-confirma modelos de provedores gratuitos dedicados (Agnes AI, LLM7, FreeTheAI, OrcaRouter, Bynara)
        try:
            await db.execute(
                """UPDATE models 
                   SET confirmed_free = 1 
                   WHERE provider_id IN ('agnes', 'llm7', 'freetheai', 'orcarouter', 'bynara', 'inkstone') AND (confirmed_free IS NULL OR confirmed_free = 0)"""
            )
            await db.commit()
        except Exception as e:
            logger.error("[database migration] erro ao atualizar confirmed_free para provedores free:", exc_info=e)

        # SambaNova e Hugging Face não oferecem mais free tier aberto para LLMs
        try:
            await db.execute("UPDATE providers SET is_free = 0 WHERE id IN ('sambanova', 'huggingface')")
            await db.execute("UPDATE models SET confirmed_free = 0 WHERE provider_id IN ('sambanova', 'huggingface')")
            await db.commit()
        except Exception as e:
            logger.error("[database migration] erro ao atualizar status do sambanova e huggingface:", exc_info=e)

        # ZenMux opera sob modelo PAYG e exige saldo/créditos pagos (HTTP 403 access_denied)
        try:
            await db.execute("UPDATE providers SET is_free = 0 WHERE id = 'zenmux'")
            await db.execute("UPDATE models SET confirmed_free = 0 WHERE provider_id = 'zenmux'")
            await db.commit()
        except Exception as e:
            logger.error("[database migration] erro ao atualizar status do zenmux:", exc_info=e)

        # Provedores gratuitos OrcaRouter e Bynara (garante is_free = 1 e chaves nos admins)
        try:
            await db.execute("UPDATE providers SET is_free = 1 WHERE id IN ('orcarouter', 'bynara', 'inkstone')")
            async with db.execute("SELECT id FROM users WHERE role = 'admin'") as cur:
                admins = await cur.fetchall()
            orca_k = (os.getenv("ORCAROUTER_API_KEY") or "").strip()
            bynara_k = (os.getenv("BYNARA_API_KEY") or "").strip()
            inkstone_k = (os.getenv("INKSTONE_API_KEY") or "").strip()
            for (admin_id,) in admins:
                if orca_k:
                    await db.execute(
                        """INSERT INTO user_api_keys (user_id, provider_id, api_key)
                           VALUES (?, 'orcarouter', ?)
                           ON CONFLICT(user_id, provider_id) DO UPDATE SET api_key = excluded.api_key
                           WHERE user_api_keys.api_key IS NULL OR user_api_keys.api_key = '' OR user_api_keys.api_key IN ('free', 'env')""",
                        (admin_id, orca_k),
                    )
                if bynara_k:
                    await db.execute(
                        """INSERT INTO user_api_keys (user_id, provider_id, api_key)
                           VALUES (?, 'bynara', ?)
                           ON CONFLICT(user_id, provider_id) DO UPDATE SET api_key = excluded.api_key
                           WHERE user_api_keys.api_key IS NULL OR user_api_keys.api_key = '' OR user_api_keys.api_key IN ('free', 'env')""",
                        (admin_id, bynara_k),
                    )
                if inkstone_k:
                    await db.execute(
                        """INSERT INTO user_api_keys (user_id, provider_id, api_key)
                           VALUES (?, 'inkstone', ?)
                           ON CONFLICT(user_id, provider_id) DO UPDATE SET api_key = excluded.api_key
                           WHERE user_api_keys.api_key IS NULL OR user_api_keys.api_key = '' OR user_api_keys.api_key IN ('free', 'env')""",
                        (admin_id, inkstone_k),
                    )
            await db.execute(
                """UPDATE models
                   SET supports_vision = 1
                   WHERE provider_id = 'inkstone'
                     AND name IN ('Sage-A1.5', 'Sage-S2.1-Flash', 'Agents-A1', 'intern-s2', 'qwen3.8-27b', 'deepseek-v4.1-flash-1017', 'kimi-k3.1-pro')
                     AND COALESCE(supports_vision, 0) = 0"""
            )
            await db.commit()
        except Exception as e:
            logger.error("[database migration] erro ao configurar status e chaves admin de orcarouter/bynara:", exc_info=e)

        # Garante que apenas os modelos de Bynara que funcionam no free tier fiquem habilitados/confirmados
        try:
            await db.execute("""
                UPDATE models
                SET enabled = 0, confirmed_free = 0
                WHERE provider_id = 'bynara'
                  AND name NOT IN ('agnes-2.5-flash', 'laguna-s-2.1', 'nemotron-3-ultra-free', 'nemotron-3.5-lightning-free')
            """)
            await db.execute("""
                UPDATE models
                SET enabled = 1, confirmed_free = 1
                WHERE provider_id = 'bynara'
                  AND name IN ('agnes-2.5-flash', 'laguna-s-2.1', 'nemotron-3-ultra-free', 'nemotron-3.5-lightning-free')
            """)
            await db.commit()
        except Exception as e:
            logger.error("[database migration] erro ao sanitizar modelos ativos de bynara:", exc_info=e)




        # Incremental migration check for user_memory
        try:
            await db.execute("SELECT id FROM user_memory LIMIT 1")
        except aiosqlite.OperationalError:
            try:
                await db.execute(
                    """
                    CREATE TABLE IF NOT EXISTS user_memory (
                        id             TEXT PRIMARY KEY,
                        user_id        TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                        category       TEXT NOT NULL,
                        fact           TEXT NOT NULL,
                        fact_key       TEXT,
                        is_active      INTEGER DEFAULT 1,
                        is_pinned      INTEGER DEFAULT 0,
                        source_conv_id TEXT REFERENCES conversations(id) ON DELETE SET NULL,
                        confidence     REAL DEFAULT 1.0,
                        created_at     TEXT DEFAULT (datetime('now')),
                        updated_at     TEXT DEFAULT (datetime('now'))
                    )
                    """
                )
                await db.execute("CREATE INDEX IF NOT EXISTS idx_user_memory_user ON user_memory(user_id)")
                await db.execute("CREATE INDEX IF NOT EXISTS idx_user_memory_key ON user_memory(user_id, fact_key) WHERE is_active = 1")
                await db.commit()
            except Exception as e:
                logger.error("[database migration] erro ao migrar user_memory:", exc_info=e)

        # Incremental migration: add fact_key, scope, project_id, scope_verified and dream columns if missing
        for col_name, col_def in [
            ("fact_key", "TEXT"),
            ("scope", "TEXT DEFAULT 'global'"),
            ("project_id", "TEXT"),
            ("scope_verified", "INTEGER DEFAULT 0"),
            ("is_active", "INTEGER DEFAULT 1"),
            ("is_pinned", "INTEGER DEFAULT 0"),
            ("status", "TEXT DEFAULT 'active'"),
            ("superseded_by_id", "TEXT"),
            ("source_dream_id", "TEXT"),
            ("consolidated_at", "TEXT"),
            ("version", "INTEGER DEFAULT 1"),
        ]:
            try:
                await db.execute(f"SELECT {col_name} FROM user_memory LIMIT 1")
            except (sqlite3.OperationalError, aiosqlite.OperationalError):
                try:
                    await db.execute(f"ALTER TABLE user_memory ADD COLUMN {col_name} {col_def}")
                    await db.commit()
                except Exception as e:
                    logger.error("[database migration] erro ao adicionar coluna %s em user_memory:", col_name, exc_info=e)

        try:
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_user_memory_scope "
                "ON user_memory(user_id, scope, project_id) WHERE is_active = 1"
            )
            await db.commit()
        except Exception as e:
            logger.error("[database migration] erro ao criar índice idx_user_memory_scope: %s", e)

        # Backfill status and create dream indexes
        try:
            await db.execute("SELECT status FROM user_memory LIMIT 1")
        except aiosqlite.OperationalError:
            try:
                await db.execute("ALTER TABLE user_memory ADD COLUMN status TEXT DEFAULT 'active'")
                await db.commit()
                # Backfill existing facts
                await db.execute("UPDATE user_memory SET status = 'active' WHERE status IS NULL")
                await db.commit()
                # Create dream indexes
                await db.execute("CREATE INDEX IF NOT EXISTS idx_user_memory_dream ON user_memory(source_dream_id)")
                await db.execute("CREATE INDEX IF NOT EXISTS idx_user_memory_consolidated ON user_memory(consolidated_at)")
                await db.commit()
            except Exception as e:
                logger.error("[database migration] erro ao migrar status:", exc_info=e)

        # Create FTS5 full-text search index for user_memory
        try:
            await db.execute("SELECT fact FROM user_memory_fts LIMIT 1")
        except aiosqlite.OperationalError:
            try:
                await db.execute("""
                    CREATE VIRTUAL TABLE IF NOT EXISTS user_memory_fts USING fts5(
                        fact,
                        category,
                        tokenize='unicode61 remove_diacritics 1',
                        content='user_memory',
                        content_rowid='rowid'
                    )
                """)
                await db.execute("""
                    CREATE TRIGGER IF NOT EXISTS user_memory_fts_ai AFTER INSERT ON user_memory BEGIN
                        INSERT INTO user_memory_fts(rowid, fact, category) VALUES (new.rowid, new.fact, new.category);
                    END;
                """)
                await db.execute("""
                    CREATE TRIGGER IF NOT EXISTS user_memory_fts_du AFTER UPDATE ON user_memory BEGIN
                        UPDATE user_memory_fts SET fact=new.fact, category=new.category WHERE rowid=old.rowid;
                    END;
                """)
                await db.execute("""
                    CREATE TRIGGER IF NOT EXISTS user_memory_fts_del AFTER DELETE ON user_memory BEGIN
                        DELETE FROM user_memory_fts WHERE rowid=old.rowid;
                    END;
                """)
                await db.commit()
                logger.info("[database migration] FTS5 index created for user_memory")
            except Exception as e:
                logger.error("[database migration] erro ao criar FTS5 index:", exc_info=e)
            await db.execute("UPDATE user_memory SET status = CASE WHEN is_active = 1 THEN 'active' ELSE 'archived' END WHERE status IS NULL OR status = ''")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_user_memory_status ON user_memory(user_id, status) WHERE status = 'active'")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_user_memory_lineage ON user_memory(superseded_by_id) WHERE superseded_by_id IS NOT NULL")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_user_memory_dream_source ON user_memory(source_dream_id) WHERE source_dream_id IS NOT NULL")
            await db.commit()
        except Exception as e:
            logger.error("[database migration] erro ao atualizar status/indexes em user_memory:", exc_info=e)

        # Dream memory tables: memory_snapshots and dream_logs
        try:
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS memory_snapshots (
                    id             TEXT PRIMARY KEY,
                    user_id        TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    trigger_type   TEXT NOT NULL,
                    facts_count    INTEGER NOT NULL,
                    snapshot_json  TEXT NOT NULL,
                    snapshot_hash  TEXT NOT NULL,
                    is_compressed  INTEGER DEFAULT 0,
                    created_at     TEXT DEFAULT (datetime('now'))
                )
                """
            )
            await db.execute("CREATE INDEX IF NOT EXISTS idx_snapshots_user ON memory_snapshots(user_id, created_at DESC)")
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS dream_logs (
                    id                 TEXT PRIMARY KEY,
                    user_id            TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    snapshot_id        TEXT REFERENCES memory_snapshots(id) ON DELETE SET NULL,
                    provider_id        TEXT NOT NULL,
                    model_id           TEXT NOT NULL,
                    facts_before       INTEGER NOT NULL,
                    facts_after        INTEGER NOT NULL,
                    facts_merged       INTEGER NOT NULL,
                    facts_superseded   INTEGER NOT NULL,
                    facts_created      INTEGER NOT NULL,
                    facts_total_active INTEGER NOT NULL,
                    duration_ms        INTEGER NOT NULL,
                    status             TEXT NOT NULL DEFAULT 'pending',
                    summary_notes      TEXT,
                    error_message      TEXT,
                    interrupted_fixed  INTEGER DEFAULT 0,
                    created_at         TEXT DEFAULT (datetime('now'))
                )
                """
            )
            await db.execute("CREATE INDEX IF NOT EXISTS idx_dream_logs_user ON dream_logs(user_id, created_at DESC)")
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS dream_breaker_state (
                    user_id              TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
                    consecutive_failures INTEGER NOT NULL DEFAULT 0,
                    opened_at            TEXT,
                    probe_until          TEXT,
                    generation           INTEGER NOT NULL DEFAULT 0,
                    updated_at           TEXT
                )
                """
            )
            await db.commit()
        except Exception as e:
            logger.error("[database migration] erro ao migrar memory_snapshots e dream_logs:", exc_info=e)

        # dream_logs — garante coluna 'status'
        try:
            await db.execute("SELECT status FROM dream_logs LIMIT 1")
        except aiosqlite.OperationalError:
            try:
                await db.execute("ALTER TABLE dream_logs ADD COLUMN status TEXT DEFAULT 'success'")
                await db.commit()
            except Exception:
                pass  # tabela nova criada pelo SCHEMA, nada a migrar

        # Phase A+: user_profiles (server-side profile + memory_enabled)
        try:
            await db.execute("SELECT user_id FROM user_profiles LIMIT 1")
        except aiosqlite.OperationalError:
            try:
                await db.execute(
                    """
                    CREATE TABLE IF NOT EXISTS user_profiles (
                        user_id              TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
                        display_name         TEXT DEFAULT '',
                        full_name            TEXT DEFAULT '',
                        occupation           TEXT DEFAULT '',
                        custom_instructions  TEXT DEFAULT '',
                        memory_enabled       INTEGER DEFAULT 1,
                        updated_at           TEXT DEFAULT (datetime('now'))
                    )
                    """
                )
                await db.commit()
            except Exception as e:
                logger.error("[database migration] erro ao criar user_profiles:", exc_info=e)

        # Phase C2: rolling summaries (global / project / conversation)
        try:
            await db.execute("SELECT id FROM user_memory_summaries LIMIT 1")
        except aiosqlite.OperationalError:
            try:
                await db.execute(
                    """
                    CREATE TABLE IF NOT EXISTS user_memory_summaries (
                        id          TEXT PRIMARY KEY,
                        user_id     TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                        scope       TEXT NOT NULL CHECK(scope IN ('global', 'project', 'conversation')),
                        scope_ref   TEXT DEFAULT '',
                        summary_md  TEXT NOT NULL,
                        updated_at  TEXT DEFAULT (datetime('now')),
                        UNIQUE(user_id, scope, scope_ref)
                    )
                    """
                )
                await db.execute(
                    "CREATE INDEX IF NOT EXISTS idx_memory_summaries_user ON user_memory_summaries(user_id, scope)"
                )
                await db.commit()
            except Exception as e:
                logger.error("[database migration] erro ao criar user_memory_summaries:", exc_info=e)

        # Phase C2: optional project tag on conversations
        try:
            await db.execute("SELECT project_tag FROM conversations LIMIT 1")
        except aiosqlite.OperationalError:
            try:
                await db.execute("ALTER TABLE conversations ADD COLUMN project_tag TEXT DEFAULT NULL")
                await db.commit()
            except Exception as e:
                logger.error("[database migration] erro ao adicionar project_tag:", exc_info=e)

        # M4: last successful memory extraction timestamp per conversation
        try:
            await db.execute("SELECT memory_extracted_at FROM conversations LIMIT 1")
        except aiosqlite.OperationalError:
            try:
                await db.execute(
                    "ALTER TABLE conversations ADD COLUMN memory_extracted_at TEXT DEFAULT NULL"
                )
                await db.commit()
            except Exception as e:
                logger.error("[database migration] erro ao adicionar memory_extracted_at:", exc_info=e)

        # Optional: embeddings on memory facts (semantic recall)
        try:
            await db.execute("SELECT embedding FROM user_memory LIMIT 1")
        except aiosqlite.OperationalError:
            try:
                await db.execute("ALTER TABLE user_memory ADD COLUMN embedding BLOB")
                await db.commit()
            except Exception as e:
                logger.error("[database migration] erro ao adicionar embedding em user_memory:", exc_info=e)

        # Projects module tables (idempotent CREATE IF NOT EXISTS via SCHEMA above + safety)
        try:
            await db.execute("SELECT id FROM projects LIMIT 1")
        except aiosqlite.OperationalError:
            try:
                await db.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS projects (
                        id                   TEXT PRIMARY KEY,
                        user_id              TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                        name                 TEXT NOT NULL,
                        description          TEXT DEFAULT '',
                        instructions         TEXT DEFAULT '',
                        model_default        TEXT,
                        is_favorite          INTEGER DEFAULT 0,
                        archived             INTEGER DEFAULT 0,
                        retrieval_top_k      INTEGER DEFAULT 6,
                        retrieval_threshold  REAL DEFAULT 0.42,
                        created_at           TEXT DEFAULT (datetime('now')),
                        updated_at           TEXT DEFAULT (datetime('now'))
                    );
                    CREATE INDEX IF NOT EXISTS idx_projects_user ON projects(user_id, updated_at);
                    CREATE TABLE IF NOT EXISTS project_files (
                        id              TEXT PRIMARY KEY,
                        project_id      TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                        filename        TEXT NOT NULL,
                        mime_type       TEXT,
                        raw_path        TEXT,
                        extracted_text  TEXT,
                        size_bytes      INTEGER DEFAULT 0,
                        index_status    TEXT DEFAULT 'pending',
                        index_error     TEXT,
                        indexed_at      TEXT,
                        created_at      TEXT DEFAULT (datetime('now'))
                    );
                    CREATE INDEX IF NOT EXISTS idx_project_files_project ON project_files(project_id);
                    CREATE TABLE IF NOT EXISTS file_chunks (
                        id               TEXT PRIMARY KEY,
                        project_file_id  TEXT NOT NULL REFERENCES project_files(id) ON DELETE CASCADE,
                        chunk_text       TEXT NOT NULL,
                        chunk_index      INTEGER NOT NULL,
                        embedding        BLOB
                    );
                    CREATE INDEX IF NOT EXISTS idx_file_chunks_file ON file_chunks(project_file_id);
                    CREATE TABLE IF NOT EXISTS chat_chunks (
                        id               TEXT PRIMARY KEY,
                        chat_session_id  TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
                        project_id       TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                        chunk_text       TEXT NOT NULL,
                        role             TEXT DEFAULT 'turn',
                        embedding        BLOB,
                        created_at       TEXT DEFAULT (datetime('now'))
                    );
                    CREATE INDEX IF NOT EXISTS idx_chat_chunks_project ON chat_chunks(project_id, created_at);
                    CREATE INDEX IF NOT EXISTS idx_chat_chunks_session ON chat_chunks(chat_session_id);
                    CREATE TABLE IF NOT EXISTS project_memory (
                        id                   TEXT PRIMARY KEY,
                        project_id           TEXT NOT NULL UNIQUE REFERENCES projects(id) ON DELETE CASCADE,
                        summary_text         TEXT DEFAULT '',
                        last_synthesized_at  TEXT,
                        source_chat_ids      TEXT DEFAULT '[]'
                    );
                    CREATE TABLE IF NOT EXISTS global_memory (
                        id                   TEXT PRIMARY KEY,
                        user_id              TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                        summary_text         TEXT DEFAULT '',
                        last_synthesized_at  TEXT
                    );
                    CREATE INDEX IF NOT EXISTS idx_global_memory_user ON global_memory(user_id);
                    """
                )
                await db.commit()
                logger.info("[OK] Projects tables: created")
            except Exception as e:
                logger.error("[database migration] erro ao criar tabelas de projects:", exc_info=e)

        # conversations.project_id (nullable) — chat avulso when NULL
        try:
            await db.execute("SELECT project_id FROM conversations LIMIT 1")
        except aiosqlite.OperationalError:
            try:
                await db.execute(
                    "ALTER TABLE conversations ADD COLUMN project_id TEXT REFERENCES projects(id) ON DELETE SET NULL"
                )
                await db.execute(
                    "CREATE INDEX IF NOT EXISTS idx_conversations_project ON conversations(project_id)"
                )
                await db.commit()
                logger.info("[OK] conversations.project_id: added")
            except Exception as e:
                logger.error("[database migration] erro ao adicionar project_id em conversations:", exc_info=e)

        # Incremental migration for image generation module
        try:
            await db.execute("SELECT id FROM image_models LIMIT 1")
        except aiosqlite.OperationalError:
            try:
                await db.execute(
                    """
                    CREATE TABLE IF NOT EXISTS image_models (
                        id            TEXT PRIMARY KEY,
                        provider_id   TEXT NOT NULL,
                        name          TEXT NOT NULL,
                        display_name  TEXT NOT NULL,
                        notes         TEXT,
                        enabled       INTEGER DEFAULT 1
                    );
                    """
                )
                await db.execute(
                    """
                    CREATE TABLE IF NOT EXISTS image_gen_config (
                        id                  INTEGER PRIMARY KEY DEFAULT 1,
                        enabled             INTEGER DEFAULT 0,
                        auto_detect         INTEGER DEFAULT 1,
                        provider_id         TEXT,
                        model_id            TEXT,
                        steps               INTEGER DEFAULT 4,
                        width               INTEGER DEFAULT 1024,
                        height              INTEGER DEFAULT 1024,
                        daily_cap_per_user  INTEGER DEFAULT 20
                    );
                    """
                )
                await db.execute(
                    """
                    CREATE TABLE IF NOT EXISTS image_gen_tasks (
                        id               TEXT PRIMARY KEY,
                        conversation_id  TEXT NOT NULL,
                        user_id          TEXT NOT NULL,
                        message_id       TEXT NOT NULL,
                        prompt           TEXT NOT NULL,
                        status           TEXT NOT NULL,
                        model_id         TEXT,
                        error_message    TEXT,
                        created_at       TEXT DEFAULT (datetime('now')),
                        started_at       TEXT,
                        completed_at     TEXT
                    );
                    """
                )
                await db.commit()
            except Exception as e:
                logger.error("[database migration] erro ao criar tabelas de image_gen:", exc_info=e)

        # Migração incremental: account_id em user_api_keys
        try:
            await db.execute("SELECT account_id FROM user_api_keys LIMIT 1")
        except aiosqlite.OperationalError:
            try:
                await db.execute("ALTER TABLE user_api_keys ADD COLUMN account_id TEXT")
                await db.commit()
            except Exception as e:
                logger.error("[database migration] erro ao adicionar account_id em user_api_keys:", exc_info=e)

        # Migração incremental: attachment_id em image_gen_tasks
        try:
            await db.execute("SELECT attachment_id FROM image_gen_tasks LIMIT 1")
        except aiosqlite.OperationalError:
            try:
                await db.execute("ALTER TABLE image_gen_tasks ADD COLUMN attachment_id TEXT")
                await db.commit()
            except Exception as e:
                logger.error("[database migration] erro ao adicionar attachment_id em image_gen_tasks:", exc_info=e)

        # Índices de image_gen_tasks
        try:
            await db.execute("CREATE INDEX IF NOT EXISTS idx_image_tasks_status ON image_gen_tasks(status, created_at)")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_image_tasks_user_day ON image_gen_tasks(user_id, created_at)")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_image_tasks_att ON image_gen_tasks(attachment_id)")
            await db.commit()
        except Exception as e:
            logger.error("[database migration] erro ao criar índices de image_gen_tasks:", exc_info=e)

        # Seed do modelo FLUX e config padrão
        try:
            await db.execute(
                """
                INSERT INTO image_models (id, provider_id, name, display_name, notes, enabled)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    name=excluded.name,
                    display_name=excluded.display_name,
                    notes=excluded.notes
                """,
                (
                    "cloudflare/flux-1-schnell",
                    "cloudflare",
                    "@cf/black-forest-labs/flux-1-schnell",
                    "FLUX.1 Schnell (Cloudflare, cota diária grátis)",
                    "~57.6 neurons/imagem (~173 imagens/dia grátis)",
                    1,
                )
            )
            await db.execute(
                """
                INSERT OR IGNORE INTO image_gen_config (id, enabled, auto_detect, provider_id, model_id, steps, width, height, daily_cap_per_user)
                VALUES (1, 0, 1, 'cloudflare', 'cloudflare/flux-1-schnell', 4, 1024, 1024, 20)
                """
            )
            await db.commit()
        except Exception as e:
            logger.error("[database migration] erro no seed de image_gen: %s", e)

        # JEV Fast: colunas fingerprint e user_id em cache_semantic para bypass ultrarrápido
        for col_name, col_def in [
            ("fingerprint", "TEXT"),
            ("user_id", "TEXT"),
        ]:
            try:
                await db.execute(f"SELECT {col_name} FROM cache_semantic LIMIT 1")
            except (sqlite3.OperationalError, aiosqlite.OperationalError):
                try:
                    await db.execute(f"ALTER TABLE cache_semantic ADD COLUMN {col_name} {col_def}")
                    await db.commit()
                except Exception as e:
                    logger.error("[database migration] erro ao adicionar coluna %s em cache_semantic: %s", col_name, e)

        try:
            await db.execute("CREATE INDEX IF NOT EXISTS idx_cache_semantic_fp ON cache_semantic(fingerprint, model_id)")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_cache_semantic_user ON cache_semantic(user_id)")
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_cache_semantic_scope_fp "
                "ON cache_semantic(user_id, model_id, fingerprint)"
            )
            await db.commit()
        except Exception as e:
            logger.error("[database migration] erro ao criar índices de cache_semantic: %s", e)

        # ── Assistente Proativo (F2.1) — tabelas, colunas e índices ─────────
        await _migrate_proactive_schema(db)

        # ── Free APIs & Tool System (Fase 0) ────────────────────────────────
        await _migrate_tool_system_schema(db)

        # ── Auditoria UX/Confiabilidade: escopo de memória, turn_state, cache e rastreio ──
        await _migrate_reliability_schema(db)

        # ── Projetos v2: versionamento de extração, jobs, proveniência e diagnósticos ──
        await _migrate_projects_v2_schema(db)

        # ── Always-on: fila durável de pós-processamento, cursores e recuperação ──
        await _migrate_always_on_schema(db)

        # ── Pesquisa aprofundada (04A): rascunho, plano congelado e job durável ──
        await _migrate_deep_research_schema(db)

        await claim_global_provider_keys(db)
        await seed_reasoning_controls(db)

        # ── Rankings determinísticos (2026-10) ──────────────────────────────
        # Linhas legadas de model_rankings ('auto-seed' aleatórias e curadoria
        # 2024-25) são substituídas pela qualidade heurística/curada atual.
        # Idempotente: só há trabalho na primeira execução após o upgrade.
        try:
            from backend.ranking.sync import migrate_legacy_rankings
            migrated = await migrate_legacy_rankings(db)
            if migrated:
                logger.info("[database migration] model_rankings: %d registros semeados/normalizados (base determinística)", migrated)
        except Exception as e:
            logger.error("[database migration] erro ao normalizar model_rankings: %s", e)

        logger.info("[OK] Ranking & Failover & Reasoning tables: initialized")
    _harden_db_permissions(DB_PATH)


def _harden_db_permissions(path: Path | str) -> None:
    """Restringe permissões do SQLite (.db, -wal, -shm) a leitura/escrita do dono (0600)."""
    base = Path(path)
    for candidate in (base, Path(f"{base}-wal"), Path(f"{base}-shm")):
        try:
            if candidate.exists():
                os.chmod(candidate, 0o600)
        except OSError:
            pass


PROACTIVE_META_DEFAULTS: dict[str, str] = {
    "proactive_enabled_global": "true",
    "proactive_max_per_hour_conv": "3",
    "proactive_max_per_day_user": "10",
    "proactive_topic_cooldown_hours": "24",
    "proactive_max_pending": "3",
    "proactive_concurrency": "2",
    "proactive_total_timeout_s": "45",
    "proactive_allow_chat_model_fallback": "false",
}


async def _migrate_proactive_schema(db: aiosqlite.Connection) -> None:
    """Migrações incrementais do Assistente Proativo (F2.1).

    Segue o padrão do projeto: ``try/except`` por bloco, índices criados
    **depois** das colunas/tabelas e ``INSERT OR IGNORE`` para as chaves de
    ``meta`` (``proactive_enabled_global`` default ``'true'``; o opt-in por
    usuário fica em ``proactive_user_settings.enabled`` default ``0``).
    """
    # F2.1.1 — insights
    try:
        await db.execute("SELECT id FROM proactive_insights LIMIT 1")
    except aiosqlite.OperationalError:
        try:
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS proactive_insights (
                    id                      TEXT PRIMARY KEY,
                    user_id                 TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    conversation_id         TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
                    source_message_id       TEXT REFERENCES messages(id) ON DELETE SET NULL,
                    delivered_message_id    TEXT REFERENCES messages(id) ON DELETE SET NULL,
                    spawned_conversation_id TEXT REFERENCES conversations(id) ON DELETE SET NULL,
                    topic                   TEXT NOT NULL,
                    topic_hash              TEXT NOT NULL,
                    entities_json           TEXT NOT NULL DEFAULT '[]',
                    category                TEXT NOT NULL,
                    confidence              REAL NOT NULL,
                    query                   TEXT,
                    status                  TEXT NOT NULL DEFAULT 'detected'
                        CHECK(status IN ('detected','researching','ready','delivered','seen',
                                         'dismissed','blocked','expired','failed')),
                    channel                 TEXT,
                    synthesized_text        TEXT,
                    reason_line             TEXT,
                    sources_json            TEXT,
                    follow_ups_json         TEXT,
                    language                TEXT,
                    emotion                 TEXT,
                    error_code              TEXT,
                    detector_model          TEXT,
                    synth_model             TEXT,
                    latency_detect_ms       INTEGER,
                    latency_research_ms     INTEGER,
                    latency_synth_ms        INTEGER,
                    created_at              TEXT DEFAULT (datetime('now')),
                    ready_at                TEXT,
                    delivered_at            TEXT,
                    seen_at                 TEXT,
                    expires_at              TEXT
                );
                """
            )
            await db.commit()
        except Exception as e:
            logger.error("[database migration] erro ao criar proactive_insights:", exc_info=e)

    # Colunas adicionadas após a primeira versão da tabela (idempotente)
    for col_name, col_def in [
        ("reason_line", "TEXT"),
        ("language", "TEXT"),
        ("emotion", "TEXT"),
        # F4: "Quero saber mais" / "Me conta aqui" (métrica know_more, sem alterar o status)
        ("know_more_at", "TEXT"),
        # F5.2.4: custo estimado (chars/4) do detector + síntese, para o dashboard admin
        ("tokens_in", "INTEGER"),
        ("tokens_out", "INTEGER"),
        # Artefato estruturado gerado em background
        ("artifact_id", "TEXT"),
        ("artifact_title", "TEXT"),
        ("artifact_content", "TEXT"),
    ]:
        try:
            await db.execute(f"SELECT {col_name} FROM proactive_insights LIMIT 1")
        except (sqlite3.OperationalError, aiosqlite.OperationalError):
            try:
                await db.execute(f"ALTER TABLE proactive_insights ADD COLUMN {col_name} {col_def}")
                await db.commit()
            except Exception as e:
                logger.error("[database migration] erro ao adicionar %s em proactive_insights: %s", col_name, e)

    # F2.1.2 — preferências por usuário (opt-in: enabled default 0)
    try:
        await db.execute("SELECT user_id FROM proactive_user_settings LIMIT 1")
    except aiosqlite.OperationalError:
        try:
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS proactive_user_settings (
                    user_id            TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
                    enabled            INTEGER DEFAULT 0,
                    sensitivity        TEXT DEFAULT 'medium',
                    categories_json    TEXT DEFAULT '["event","news","product","place"]',
                    quiet_hours_json   TEXT,
                    onboarding_seen_at TEXT,
                    updated_at         TEXT DEFAULT (datetime('now'))
                );
                """
            )
            await db.commit()
        except Exception as e:
            logger.error("[database migration] erro ao criar proactive_user_settings:", exc_info=e)

    # Colunas incrementais em proactive_user_settings (F6/F7/F9)
    for col_name, col_def in [
        ("push_enabled", "INTEGER DEFAULT 0"),
        ("persona_style", "TEXT DEFAULT 'lumi'"),
        ("selected_pet", "TEXT DEFAULT 'lumi'"),
        ("pet_widget_enabled", "INTEGER DEFAULT 1"),
    ]:
        try:
            await db.execute(f"SELECT {col_name} FROM proactive_user_settings LIMIT 1")
        except (sqlite3.OperationalError, aiosqlite.OperationalError):
            try:
                await db.execute(f"ALTER TABLE proactive_user_settings ADD COLUMN {col_name} {col_def}")
                await db.commit()
            except Exception as e:
                logger.error("[database migration] erro ao adicionar %s em proactive_user_settings: %s", col_name, e)

    # F9.1.1 — proactive_memories (Acúmulo de tópicos e sinais em background)
    try:
        await db.execute("SELECT id FROM proactive_memories LIMIT 1")
    except aiosqlite.OperationalError:
        try:
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS proactive_memories (
                    id                  TEXT PRIMARY KEY,
                    user_id             TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    topic_category      TEXT NOT NULL,
                    topic_key           TEXT NOT NULL,
                    signal_count        INTEGER NOT NULL DEFAULT 1,
                    accumulated_context TEXT NOT NULL DEFAULT '{}',
                    insight_ready_id    TEXT REFERENCES proactive_insights(id) ON DELETE SET NULL,
                    status              TEXT NOT NULL DEFAULT 'accumulating'
                        CHECK(status IN ('accumulating', 'ready_to_prompt', 'delivered', 'archived')),
                    last_signal_at      TEXT DEFAULT (datetime('now')),
                    created_at          TEXT DEFAULT (datetime('now'))
                );
                """
            )
            await db.commit()
        except Exception as e:
            logger.error("[database migration] erro ao criar proactive_memories:", exc_info=e)

    # F8.1.1 — proactive_bots (Bots especialistas com instruções e avatares)
    try:
        await db.execute("SELECT id FROM proactive_bots LIMIT 1")
    except aiosqlite.OperationalError:
        try:
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS proactive_bots (
                    id                  TEXT PRIMARY KEY,
                    user_id             TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    name                TEXT NOT NULL,
                    title               TEXT,
                    description         TEXT,
                    system_instructions TEXT,
                    color_hex           TEXT NOT NULL DEFAULT '#3EC5A8',
                    avatar_shape        TEXT NOT NULL DEFAULT 'circle',
                    mascot_id           TEXT DEFAULT 'nex',
                    computer_mode       TEXT NOT NULL DEFAULT 'shared',
                    ambient_enabled     INTEGER NOT NULL DEFAULT 1,
                    ambient_rules       TEXT,
                    created_at          TEXT DEFAULT (datetime('now')),
                    updated_at          TEXT DEFAULT (datetime('now'))
                );
                """
            )
            await db.commit()
        except Exception as e:
            logger.error("[database migration] erro ao criar proactive_bots:", exc_info=e)

    # F8.1.1 — proactive_routines (Rotinas cron/intervalo para bots especialistas)
    try:
        await db.execute("SELECT id FROM proactive_routines LIMIT 1")
    except aiosqlite.OperationalError:
        try:
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS proactive_routines (
                    id           TEXT PRIMARY KEY,
                    bot_id       TEXT NOT NULL REFERENCES proactive_bots(id) ON DELETE CASCADE,
                    user_id      TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    name         TEXT NOT NULL,
                    prompt       TEXT NOT NULL,
                    timing_type  TEXT NOT NULL DEFAULT 'interval',
                    timing_value TEXT NOT NULL,
                    last_run_at  TEXT,
                    next_run_at  TEXT,
                    is_active    INTEGER NOT NULL DEFAULT 1,
                    created_at   TEXT DEFAULT (datetime('now'))
                );
                """
            )
            await db.commit()
        except Exception as e:
            logger.error("[database migration] erro ao criar proactive_routines:", exc_info=e)

    # F6.1.2 — push_subscriptions (Web Push no PWA)
    try:
        await db.execute("SELECT id FROM push_subscriptions LIMIT 1")
    except aiosqlite.OperationalError:
        try:
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS push_subscriptions (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id         TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    endpoint        TEXT UNIQUE NOT NULL,
                    p256dh          TEXT NOT NULL,
                    auth            TEXT NOT NULL,
                    user_agent      TEXT,
                    created_at      TEXT DEFAULT (datetime('now')),
                    last_success_at TEXT,
                    failures        INTEGER DEFAULT 0
                );
                """
            )
            await db.commit()
        except Exception as e:
            logger.error("[database migration] erro ao criar push_subscriptions:", exc_info=e)

    # F2.1.3 — blocklist de tópicos
    try:
        await db.execute("SELECT user_id FROM proactive_topic_blocklist LIMIT 1")
    except aiosqlite.OperationalError:
        try:
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS proactive_topic_blocklist (
                    user_id     TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    topic_hash  TEXT NOT NULL,
                    topic_label TEXT,
                    created_at  TEXT DEFAULT (datetime('now')),
                    PRIMARY KEY (user_id, topic_hash)
                );
                """
            )
            await db.commit()
        except Exception as e:
            logger.error("[database migration] erro ao criar proactive_topic_blocklist:", exc_info=e)

    # F2.1.4 — messages.kind / messages.proactive_insight_id
    for col_name, col_def in [
        ("kind", "TEXT DEFAULT 'normal'"),
        ("proactive_insight_id", "TEXT"),
    ]:
        try:
            await db.execute(f"SELECT {col_name} FROM messages LIMIT 1")
        except (sqlite3.OperationalError, aiosqlite.OperationalError):
            try:
                await db.execute(f"ALTER TABLE messages ADD COLUMN {col_name} {col_def}")
                await db.commit()
            except Exception as e:
                logger.error("[database migration] erro ao adicionar %s em messages: %s", col_name, e)

    # F2.1.5 — conversations.origin_insight_id (usado pela F3, "Me conta aqui")
    try:
        await db.execute("SELECT origin_insight_id FROM conversations LIMIT 1")
    except (sqlite3.OperationalError, aiosqlite.OperationalError):
        try:
            await db.execute("ALTER TABLE conversations ADD COLUMN origin_insight_id TEXT")
            await db.commit()
        except Exception as e:
            logger.error("[database migration] erro ao adicionar origin_insight_id em conversations: %s", e)

    # Índices — sempre depois do bloco de migração (AGENTS.md)
    try:
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_proactive_user_status "
            "ON proactive_insights(user_id, status, created_at DESC)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_proactive_topic_recent "
            "ON proactive_insights(user_id, topic_hash, created_at DESC)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_proactive_conv "
            "ON proactive_insights(conversation_id, created_at DESC)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_messages_kind_proactive "
            "ON messages(conversation_id) WHERE kind = 'proactive'"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_push_subs_user "
            "ON push_subscriptions(user_id)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_proactive_memories_user_status "
            "ON proactive_memories(user_id, status)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_proactive_memories_topic "
            "ON proactive_memories(user_id, topic_category, topic_key)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_proactive_bots_user "
            "ON proactive_bots(user_id)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_proactive_routines_next "
            "ON proactive_routines(is_active, next_run_at)"
        )
        await db.commit()
    except Exception as e:
        logger.error("[database migration] erro ao criar índices do assistente proativo: %s", e)

    # Normalização de tipos de artifacts criados pelo assistente proativo
    try:
        await db.execute("UPDATE artifacts SET type = 'markdown' WHERE type = 'text/markdown'")
        await db.commit()
    except Exception as e:
        logger.debug("[database migration] normalizacao artifacts type markdown: %s", e)

    # F2.1.6 — chaves de meta (admin). INSERT OR IGNORE preserva valores já editados.
    try:
        for key, value in PROACTIVE_META_DEFAULTS.items():
            await db.execute(
                "INSERT OR IGNORE INTO meta (key, value) VALUES (?, ?)", (key, value)
            )
        await db.commit()
    except Exception as e:
        logger.error("[database migration] erro ao semear meta do assistente proativo: %s", e)


# ── Free APIs & Tool System Schema & Seed Data (Fase 0 - 5) ─────────────

TOOL_META_DEFAULTS: dict[str, str] = {
    "tool_global_enabled": "true",
    "tool_auto_detection": "true",
    "tool_rate_limit_per_user": "10",
    "tool_weather_ttl": "900",
    "tool_currency_ttl": "300",
    "tool_brasil_cep_ttl": "604800",
    "tool_brasil_cnpj_ttl": "86400",
    "tool_knowledge_ttl": "86400",
    "tool_news_ttl": "1800",
    "tool_translation_ttl": "2592000",
    "tool_geo_ttl": "604800",
    "tool_diagrams_ttl": "3600",
}

INITIAL_TOOL_FAMILIES = [
    ("weather", "Clima", "Previsão do tempo e dados meteorológicos em tempo real", 1),
    ("currency", "Câmbio", "Cotações de moedas e conversões cambiais em tempo real", 1),
    ("brasil", "Brasil", "Consultas de CEP, CNPJ, DDD, bancos e feriados nacionais", 1),
    ("knowledge", "Conhecimento", "Fatos verificáveis, resumos enciclopédicos e livros", 1),
    ("news", "Notícias", "Últimas notícias e manchetes nacionais e internacionais", 1),
    ("translation", "Tradução", "Tradução neural entre diversos idiomas", 1),
    ("geo", "Geolocalização", "Geocodificação direta e reversa com coordenadas", 1),
    ("fun", "Curiosidades", "Fatos curiosos, animais e conselhos divertidos", 1),
    ("code_exec", "Execução de Código", "Execução server-side de código em 70+ linguagens (Piston/Judge0)", 1),
    ("diagrams", "Diagramas", "Renderização de diagramas Mermaid, PlantUML e gráficos", 1),
]

INITIAL_TOOL_PROVIDERS = [
    # Weather
    ("open_meteo", "weather", "Open-Meteo", "https://api.open-meteo.com/v1", 0, None, 1, 1),
    ("wttr_in", "weather", "wttr.in", "https://wttr.in", 0, None, 2, 1),
    ("hg_brasil_weather", "weather", "HG Brasil Clima", "https://api.hgbrasil.com/weather", 1, "HG_BRASIL_KEY", 3, 1),
    # Currency
    ("awesomeapi", "currency", "AwesomeAPI", "https://economia.awesomeapi.com.br/json", 0, None, 1, 1),
    ("frankfurter", "currency", "Frankfurter", "https://api.frankfurter.app", 0, None, 2, 1),
    # Brasil
    ("brasilapi", "brasil", "BrasilAPI", "https://brasilapi.com.br/api", 0, None, 1, 1),
    ("viacep", "brasil", "ViaCEP", "https://viacep.com.br/ws", 0, None, 2, 1),
    # Knowledge
    ("wikipedia", "knowledge", "Wikipedia", "https://wikipedia.org", 0, None, 1, 1),
    ("open_library", "knowledge", "Open Library", "https://openlibrary.org", 0, None, 2, 1),
    # News
    ("gnews", "news", "GNews", "https://gnews.io/api/v4", 1, "GNEWS_API_KEY", 1, 1),
    ("currents", "news", "Currents", "https://api.currentsapi.services/v1", 1, "CURRENTS_API_KEY", 2, 1),
    ("ddg_news", "news", "DuckDuckGo News", "https://duckduckgo.com", 0, None, 3, 1),
    # Translation
    ("libretranslate", "translation", "LibreTranslate", "https://libretranslate.com", 0, "LIBRETRANSLATE_API_KEY", 1, 1),
    ("mymemory", "translation", "MyMemory", "https://api.mymemory.translated.net", 0, None, 2, 1),
    # Geo
    ("nominatim", "geo", "Nominatim OSM", "https://nominatim.openstreetmap.org", 0, None, 1, 1),
    ("open_meteo_geo", "geo", "Open-Meteo Geo", "https://geocoding-api.open-meteo.com/v1", 0, None, 2, 1),
    # Fun
    ("random_facts", "fun", "Random Facts & Fun", "https://uselessfacts.jsph.pl", 0, None, 1, 1),
    # Code Exec
    ("wandbox", "code_exec", "Wandbox Engine", "https://wandbox.org/api", 0, None, 1, 1),
    ("piston", "code_exec", "Piston Engine", "https://emkc.org/api/v2/piston", 0, None, 2, 1),
    ("judge0", "code_exec", "Judge0 CE", "https://judge0-ce.p.rapidapi.com", 1, "JUDGE0_RAPIDAPI_KEY", 3, 1),
    # Diagrams
    ("kroki", "diagrams", "Kroki", "https://kroki.io", 0, None, 1, 1),
    ("quickchart", "diagrams", "QuickChart", "https://quickchart.io", 0, None, 2, 1),
]


async def _migrate_tool_system_schema(db: aiosqlite.Connection) -> None:
    """Migrações incrementais do sistema de ferramentas e APIs públicas (Free APIs)."""
    # 1. tool_families
    try:
        await db.execute("SELECT id FROM tool_families LIMIT 1")
    except aiosqlite.OperationalError:
        try:
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS tool_families (
                    id           TEXT PRIMARY KEY,
                    display_name TEXT NOT NULL,
                    description  TEXT,
                    enabled      INTEGER DEFAULT 1,
                    created_at   TEXT DEFAULT (datetime('now'))
                );
                """
            )
            await db.commit()
        except Exception as e:
            logger.error("[database migration] erro ao criar tool_families: %s", e)

    # 2. tool_providers
    try:
        await db.execute("SELECT id FROM tool_providers LIMIT 1")
    except aiosqlite.OperationalError:
        try:
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS tool_providers (
                    id             TEXT PRIMARY KEY,
                    family_id      TEXT NOT NULL REFERENCES tool_families(id) ON DELETE CASCADE,
                    display_name   TEXT NOT NULL,
                    base_url       TEXT NOT NULL,
                    requires_key   INTEGER DEFAULT 0,
                    env_key_name   TEXT,
                    fallback_order INTEGER NOT NULL,
                    enabled        INTEGER DEFAULT 1,
                    created_at     TEXT DEFAULT (datetime('now')),
                    UNIQUE(family_id, fallback_order)
                );
                """
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_tool_providers_family ON tool_providers(family_id, fallback_order);"
            )
            await db.commit()
        except Exception as e:
            logger.error("[database migration] erro ao criar tool_providers: %s", e)

    # 3. tool_provider_quota
    try:
        await db.execute("SELECT provider_id FROM tool_provider_quota LIMIT 1")
    except aiosqlite.OperationalError:
        try:
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS tool_provider_quota (
                    provider_id        TEXT PRIMARY KEY REFERENCES tool_providers(id) ON DELETE CASCADE,
                    status             TEXT DEFAULT 'available',
                    consecutive_errors INTEGER DEFAULT 0,
                    exhausted_at       TEXT,
                    estimated_reset_at TEXT,
                    last_error_message TEXT
                );
                """
            )
            await db.commit()
        except Exception as e:
            logger.error("[database migration] erro ao criar tool_provider_quota: %s", e)

    # 4. tool_cache
    try:
        await db.execute("SELECT cache_key FROM tool_cache LIMIT 1")
    except aiosqlite.OperationalError:
        try:
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS tool_cache (
                    cache_key   TEXT PRIMARY KEY,
                    family      TEXT NOT NULL,
                    provider    TEXT NOT NULL,
                    response    TEXT NOT NULL,
                    created_at  TEXT NOT NULL,
                    expires_at  TEXT NOT NULL,
                    hit_count   INTEGER DEFAULT 0
                );
                """
            )
            await db.execute("CREATE INDEX IF NOT EXISTS idx_tool_cache_expires ON tool_cache(expires_at);")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_tool_cache_family ON tool_cache(family);")
            await db.commit()
        except Exception as e:
            logger.error("[database migration] erro ao criar tool_cache: %s", e)

    # 5. tool_usage_log
    try:
        await db.execute("SELECT id FROM tool_usage_log LIMIT 1")
    except aiosqlite.OperationalError:
        try:
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS tool_usage_log (
                    id              TEXT PRIMARY KEY,
                    family          TEXT NOT NULL,
                    provider_id     TEXT NOT NULL,
                    user_id         TEXT,
                    conversation_id TEXT,
                    cache_hit       INTEGER DEFAULT 0,
                    latency_ms      REAL,
                    status          TEXT,
                    error_message   TEXT,
                    created_at      TEXT DEFAULT (datetime('now'))
                );
                """
            )
            await db.execute("CREATE INDEX IF NOT EXISTS idx_tool_usage_family ON tool_usage_log(family, created_at);")
            await db.commit()
        except Exception as e:
            logger.error("[database migration] erro ao criar tool_usage_log: %s", e)

    # 6. public_apis_registry
    try:
        await db.execute("SELECT id FROM public_apis_registry LIMIT 1")
    except aiosqlite.OperationalError:
        try:
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS public_apis_registry (
                    id            TEXT PRIMARY KEY,
                    api_name      TEXT NOT NULL,
                    description   TEXT,
                    auth          TEXT,
                    https         INTEGER DEFAULT 1,
                    cors          TEXT,
                    category      TEXT,
                    url           TEXT NOT NULL,
                    discovered_at TEXT DEFAULT (datetime('now')),
                    relevance     TEXT DEFAULT 'unknown',
                    integrated    INTEGER DEFAULT 0
                );
                """
            )
            await db.execute("CREATE INDEX IF NOT EXISTS idx_public_apis_relevance ON public_apis_registry(relevance);")
            await db.commit()
        except Exception as e:
            logger.error("[database migration] erro ao criar public_apis_registry: %s", e)

    # 7. users.tool_auto_detection
    try:
        await db.execute("SELECT tool_auto_detection FROM users LIMIT 1")
    except aiosqlite.OperationalError:
        try:
            await db.execute("ALTER TABLE users ADD COLUMN tool_auto_detection INTEGER DEFAULT 1")
            await db.commit()
        except Exception as e:
            logger.error("[database migration] erro ao adicionar tool_auto_detection em users: %s", e)

    # 8. Seed inicial das famílias (idempotente)
    try:
        for fid, dname, desc, en in INITIAL_TOOL_FAMILIES:
            await db.execute(
                """
                INSERT INTO tool_families (id, display_name, description, enabled)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET display_name = excluded.display_name, description = excluded.description
                """,
                (fid, dname, desc, en)
            )
        await db.commit()
    except Exception as e:
        logger.error("[database migration] erro ao semear tool_families: %s", e)

    # 9. Seed inicial dos provedores (idempotente)
    try:
        try:
            await db.execute("UPDATE tool_providers SET fallback_order = fallback_order + 100")
            await db.commit()
        except Exception:
            pass

        for pid, fid, dname, burl, reqk, envk, forder, en in INITIAL_TOOL_PROVIDERS:
            await db.execute(
                """
                INSERT INTO tool_providers (id, family_id, display_name, base_url, requires_key, env_key_name, fallback_order, enabled)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    family_id = excluded.family_id,
                    display_name = excluded.display_name,
                    base_url = excluded.base_url,
                    requires_key = excluded.requires_key,
                    env_key_name = excluded.env_key_name,
                    fallback_order = excluded.fallback_order
                """,
                (pid, fid, dname, burl, reqk, envk, forder, en)
            )
            # Inicializa quota com status 'available' se não existir
            await db.execute(
                "INSERT OR IGNORE INTO tool_provider_quota (provider_id, status) VALUES (?, 'available')",
                (pid,)
            )
        await db.commit()
    except Exception as e:
        logger.error("[database migration] erro ao semear tool_providers: %s", e)

    # 10. Chaves padrão em meta
    try:
        for key, value in TOOL_META_DEFAULTS.items():
            await db.execute("INSERT OR IGNORE INTO meta (key, value) VALUES (?, ?)", (key, value))
        await db.commit()
    except Exception as e:
        logger.error("[database migration] erro ao semear TOOL_META_DEFAULTS: %s", e)


async def _migrate_reliability_schema(db: aiosqlite.Connection) -> None:
    """Migrações incrementais da auditoria UX/Confiabilidade (escopo de memória, turn_state, rastreio)."""
    # 1. Colunas incrementais em messages (rastreamento de memória usada e status de relay/turno)
    for col_name, col_def in [
        ("memory_used_json", "TEXT"),
        ("relay_status", "TEXT"),
        ("turn_status", "TEXT"),
    ]:
        try:
            await db.execute(f"SELECT {col_name} FROM messages LIMIT 1")
        except (sqlite3.OperationalError, aiosqlite.OperationalError):
            try:
                await db.execute(f"ALTER TABLE messages ADD COLUMN {col_name} {col_def}")
                await db.commit()
            except Exception as e:
                logger.error("[database migration] erro ao adicionar %s em messages: %s", col_name, e)

    # 2. Coluna user_id em cache_exact para invalidação por usuário
    try:
        await db.execute("SELECT user_id FROM cache_exact LIMIT 1")
    except (sqlite3.OperationalError, aiosqlite.OperationalError):
        try:
            await db.execute("ALTER TABLE cache_exact ADD COLUMN user_id TEXT")
            await db.commit()
        except Exception as e:
            logger.error("[database migration] erro ao adicionar user_id em cache_exact: %s", e)

    try:
        await db.execute("CREATE INDEX IF NOT EXISTS idx_cache_exact_user ON cache_exact(user_id)")
        await db.commit()
    except Exception as e:
        logger.error("[database migration] erro ao criar idx_cache_exact_user: %s", e)

    # 3. Tabela chat_turn_state para reconciliação durável por request_id e efeitos idempotentes
    try:
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS chat_turn_state (
                id                   TEXT PRIMARY KEY,
                user_id              TEXT NOT NULL,
                request_id           TEXT NOT NULL,
                conversation_id      TEXT,
                project_id           TEXT,
                user_message_id      TEXT,
                assistant_message_id TEXT,
                status               TEXT NOT NULL DEFAULT 'accepted',
                partial_content      TEXT DEFAULT '',
                model_id             TEXT,
                provider_id          TEXT,
                error_message        TEXT,
                tool_effects_json    TEXT,
                web_search_mode      TEXT,
                created_at           TEXT DEFAULT (datetime('now')),
                updated_at           TEXT DEFAULT (datetime('now')),
                UNIQUE(user_id, request_id)
            )
            """
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_chat_turn_state_user_req ON chat_turn_state(user_id, request_id)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_chat_turn_state_conv ON chat_turn_state(user_id, conversation_id, updated_at DESC)"
        )
        await db.commit()
    except Exception as e:
        logger.error("[database migration] erro ao criar chat_turn_state: %s", e)

    # 3b. Modo de busca efetivo gravado no primeiro aceite do pedido: na
    # retomada do mesmo (user_id, request_id) o valor gravado vence o payload.
    # Registros antigos ficam com NULL (comportamento legado preservado).
    try:
        await db.execute("ALTER TABLE chat_turn_state ADD COLUMN web_search_mode TEXT")
        await db.commit()
    except (sqlite3.OperationalError, aiosqlite.OperationalError):
        pass

    # 3c. Escolha de uso de memória gravada no primeiro aceite do pedido:
    # NULL = registro legado (segue o payload, padrão ligado); 1/0 = decisão
    # já aceita para (user_id, request_id), preservada em retry/reconexão.
    try:
        await db.execute("ALTER TABLE chat_turn_state ADD COLUMN memory_enabled INTEGER")
        await db.commit()
    except (sqlite3.OperationalError, aiosqlite.OperationalError):
        pass

    # 3d. Elegibilidade de memória por mensagem: turnos com use_memory=false
    # não podem alimentar a extração posterior (job de fim de turno nem
    # rotina de ociosas). DEFAULT 1 preserva mensagens antigas.
    try:
        await db.execute("ALTER TABLE messages ADD COLUMN memory_eligible INTEGER DEFAULT 1")
        await db.commit()
    except (sqlite3.OperationalError, aiosqlite.OperationalError):
        pass

    # 4. Backfill idempotente de escopo para fatos legados de user_memory
    try:
        async with db.execute("SELECT value FROM meta WHERE key = 'memory_scope_backfilled_v1'") as cur:
            already = await cur.fetchone()
        if not already:
            async with db.execute(
                """SELECT m.id, m.user_id, m.category, m.fact_key, m.source_conv_id,
                          m.scope_verified, c.id AS conv_id, c.project_id AS c_project_id,
                          c.project_tag AS c_project_tag
                   FROM user_memory m
                   LEFT JOIN conversations c ON c.id = m.source_conv_id AND c.user_id = m.user_id
                   WHERE COALESCE(m.scope_verified, 0) = 0"""
            ) as cur:
                legacy_rows = await cur.fetchall()
            for r_id, _uid, r_cat, r_key, r_conv, _sv, conv_id, c_proj_id, c_proj_tag in legacy_rows:
                key_l = (r_key or "").lower()
                if c_proj_id:
                    new_scope, new_pid = "project", c_proj_id
                elif r_conv and not conv_id:
                    new_scope, new_pid = "unknown", None
                elif (c_proj_tag or "").strip() or r_cat == "project" or key_l.startswith("project."):
                    new_scope, new_pid = "unknown", None
                else:
                    new_scope, new_pid = "global", None
                new_verified = 0 if new_scope == "unknown" else 1
                await db.execute(
                    "UPDATE user_memory SET scope = ?, project_id = ?, scope_verified = ? WHERE id = ?",
                    (new_scope, new_pid, new_verified, r_id),
                )
            await db.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('memory_scope_backfilled_v1', '1')"
            )
            await db.commit()
    except Exception as e:
        logger.error("[database migration] erro ao fazer backfill de escopo de memória: %s", e)


async def _migrate_projects_v2_schema(db: aiosqlite.Connection) -> None:
    """Migrações incrementais do módulo de Projetos (versionamento, proveniência, jobs, diagnóstico)."""
    # 1. Coluna project_sources_json em messages
    try:
        await db.execute("SELECT project_sources_json FROM messages LIMIT 1")
    except (sqlite3.OperationalError, aiosqlite.OperationalError):
        try:
            await db.execute("ALTER TABLE messages ADD COLUMN project_sources_json TEXT")
            await db.commit()
        except Exception as e:
            logger.error("[database migration] erro ao adicionar project_sources_json em messages: %s", e)

    # 2. Colunas incrementais em project_files
    for col_name, col_def in [
        ("active_version_id", "TEXT"),
        ("extractor_version", "TEXT"),
        ("extraction_status", "TEXT DEFAULT 'complete'"),
        ("extraction_coverage_json", "TEXT"),
        ("search_capability", "TEXT DEFAULT 'semantic_and_lexical'"),
        ("version_number", "INTEGER DEFAULT 1"),
    ]:
        try:
            await db.execute(f"SELECT {col_name} FROM project_files LIMIT 1")
        except (sqlite3.OperationalError, aiosqlite.OperationalError):
            try:
                await db.execute(f"ALTER TABLE project_files ADD COLUMN {col_name} {col_def}")
                await db.commit()
            except Exception as e:
                logger.error("[database migration] erro ao adicionar %s em project_files: %s", col_name, e)

    # 3. Tabela project_file_versions (revisões imutáveis e troca atômica)
    try:
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS project_file_versions (
                id                 TEXT PRIMARY KEY,
                project_file_id    TEXT NOT NULL REFERENCES project_files(id) ON DELETE CASCADE,
                version_number     INTEGER NOT NULL DEFAULT 1,
                file_hash          TEXT,
                size_bytes         INTEGER DEFAULT 0,
                raw_path           TEXT,
                extractor_version  TEXT,
                extracted_text     TEXT,
                coverage_json      TEXT,
                status             TEXT NOT NULL DEFAULT 'pending',
                error_message      TEXT,
                created_at         TEXT DEFAULT (datetime('now')),
                activated_at       TEXT
            )
            """
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_project_file_versions_file ON project_file_versions(project_file_id, version_number DESC)"
        )
        await db.commit()
    except Exception as e:
        logger.error("[database migration] erro ao criar project_file_versions: %s", e)

    # 4. Tabela file_units (unidades estruturadas com localizador: página, tabela, linhas, seção)
    try:
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS file_units (
                id               TEXT PRIMARY KEY,
                project_file_id  TEXT NOT NULL REFERENCES project_files(id) ON DELETE CASCADE,
                version_id       TEXT,
                unit_index       INTEGER NOT NULL,
                locator          TEXT,
                unit_type        TEXT DEFAULT 'text',
                content          TEXT NOT NULL,
                token_count      INTEGER DEFAULT 0
            )
            """
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_file_units_file_ver ON file_units(project_file_id, version_id, unit_index)"
        )
        await db.commit()
    except Exception as e:
        logger.error("[database migration] erro ao criar file_units: %s", e)

    # 5. Colunas incrementais em file_chunks
    for col_name, col_def in [
        ("version_id", "TEXT"),
        ("unit_id", "TEXT"),
        ("locator", "TEXT"),
    ]:
        try:
            await db.execute(f"SELECT {col_name} FROM file_chunks LIMIT 1")
        except (sqlite3.OperationalError, aiosqlite.OperationalError):
            try:
                await db.execute(f"ALTER TABLE file_chunks ADD COLUMN {col_name} {col_def}")
                await db.commit()
            except Exception as e:
                logger.error("[database migration] erro ao adicionar %s em file_chunks: %s", col_name, e)

    try:
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_file_chunks_version ON file_chunks(project_file_id, version_id)"
        )
        await db.commit()
    except Exception:
        pass

    # 6. Tabela project_index_jobs (fila persistida com retomada pós-reinício)
    try:
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS project_index_jobs (
                id               TEXT PRIMARY KEY,
                project_id       TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                project_file_id  TEXT NOT NULL REFERENCES project_files(id) ON DELETE CASCADE,
                version_id       TEXT,
                job_type         TEXT NOT NULL DEFAULT 'file_index',
                status           TEXT NOT NULL DEFAULT 'pending',
                progress         INTEGER DEFAULT 0,
                total_items      INTEGER DEFAULT 0,
                attempt_count    INTEGER DEFAULT 0,
                last_error       TEXT,
                created_at       TEXT DEFAULT (datetime('now')),
                updated_at       TEXT DEFAULT (datetime('now'))
            )
            """
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_project_index_jobs_status ON project_index_jobs(status, updated_at)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_project_index_jobs_file ON project_index_jobs(project_file_id, version_id)"
        )
        await db.commit()
    except Exception as e:
        logger.error("[database migration] erro ao criar project_index_jobs: %s", e)

    # 7. Colunas incrementais em chat_chunks para idempotência e proveniência
    for col_name, col_def in [
        ("user_message_id", "TEXT"),
        ("assistant_message_id", "TEXT"),
        ("turn_index", "INTEGER"),
        ("segment_index", "INTEGER DEFAULT 0"),
        ("content_hash", "TEXT"),
    ]:
        try:
            await db.execute(f"SELECT {col_name} FROM chat_chunks LIMIT 1")
        except (sqlite3.OperationalError, aiosqlite.OperationalError):
            try:
                await db.execute(f"ALTER TABLE chat_chunks ADD COLUMN {col_name} {col_def}")
                await db.commit()
            except Exception as e:
                logger.error("[database migration] erro ao adicionar %s em chat_chunks: %s", col_name, e)

    try:
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_chat_chunks_msg_seg ON chat_chunks(chat_session_id, user_message_id, segment_index)"
        )
        await db.commit()
    except Exception:
        pass

    # 8. Colunas incrementais em project_memory (separação manual vs automática e proveniência)
    for col_name, col_def in [
        ("manual_notes", "TEXT DEFAULT ''"),
        ("auto_summary_text", "TEXT DEFAULT ''"),
        ("source_message_ids", "TEXT DEFAULT '[]'"),
        ("invalidated_at", "TEXT"),
    ]:
        try:
            await db.execute(f"SELECT {col_name} FROM project_memory LIMIT 1")
        except (sqlite3.OperationalError, aiosqlite.OperationalError):
            try:
                await db.execute(f"ALTER TABLE project_memory ADD COLUMN {col_name} {col_def}")
                await db.commit()
            except Exception as e:
                logger.error("[database migration] erro ao adicionar %s em project_memory: %s", col_name, e)

    # 9. Tabela project_retrieval_telemetry (apenas contagens, latências e motivos de corte)
    try:
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS project_retrieval_telemetry (
                id                    TEXT PRIMARY KEY,
                project_id            TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                conversation_id       TEXT,
                search_mode           TEXT,
                candidates_found      INTEGER DEFAULT 0,
                selected_count        INTEGER DEFAULT 0,
                sent_count            INTEGER DEFAULT 0,
                file_candidates_found INTEGER DEFAULT 0,
                file_sent_count       INTEGER DEFAULT 0,
                trim_reasons_json     TEXT DEFAULT '[]',
                latency_ms            REAL DEFAULT 0,
                created_at            TEXT DEFAULT (datetime('now'))
            )
            """
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_project_ret_tel_proj ON project_retrieval_telemetry(project_id, created_at DESC)"
        )
        await db.commit()
    except Exception as e:
        logger.error("[database migration] erro ao criar project_retrieval_telemetry: %s", e)


async def _migrate_always_on_schema(db: aiosqlite.Connection) -> None:
    """Migrações incrementais do harness Always-On (fila durável, cursores e épocas de memória)."""
    # 1. Tabela background_jobs (apenas referências, estado, tentativas e lease — sem prompts/texto)
    try:
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS background_jobs (
                id                    TEXT PRIMARY KEY,
                job_type              TEXT NOT NULL,
                user_id               TEXT NOT NULL,
                conversation_id       TEXT,
                project_id            TEXT,
                user_message_id       TEXT,
                assistant_message_id  TEXT,
                request_id            TEXT,
                model_id              TEXT,
                provider_id           TEXT,
                dedup_key             TEXT,
                status                TEXT NOT NULL DEFAULT 'pending',
                attempts              INTEGER NOT NULL DEFAULT 0,
                max_attempts          INTEGER NOT NULL DEFAULT 5,
                lease_owner           TEXT,
                lease_expires_at      TEXT,
                next_eligible_at      TEXT DEFAULT (datetime('now')),
                last_error_code       TEXT,
                memory_epoch          INTEGER DEFAULT 0,
                created_at            TEXT DEFAULT (datetime('now')),
                updated_at            TEXT DEFAULT (datetime('now')),
                completed_at          TEXT,
                invalidated_at        TEXT
            )
            """
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_bg_jobs_claim ON background_jobs(status, next_eligible_at, created_at)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_bg_jobs_conv ON background_jobs(conversation_id, status)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_bg_jobs_proj ON background_jobs(project_id, status)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_bg_jobs_user ON background_jobs(user_id, job_type, status)"
        )
        await db.execute(
            """CREATE UNIQUE INDEX IF NOT EXISTS idx_bg_jobs_active_dedup
               ON background_jobs(dedup_key)
               WHERE status IN ('pending', 'running') AND invalidated_at IS NULL AND dedup_key IS NOT NULL"""
        )
        await db.commit()
    except Exception as e:
        logger.error("[database migration] erro ao criar background_jobs: %s", e)

    # 2. Cursor monotônico de extração em conversations
    try:
        await db.execute("SELECT memory_extracted_up_to_rowid FROM conversations LIMIT 1")
    except (sqlite3.OperationalError, aiosqlite.OperationalError):
        try:
            await db.execute("ALTER TABLE conversations ADD COLUMN memory_extracted_up_to_rowid INTEGER DEFAULT 0")
            await db.commit()
        except Exception as e:
            logger.error("[database migration] erro ao adicionar memory_extracted_up_to_rowid em conversations: %s", e)

    # 3. Época de memória em user_profiles para invalidar extrações em voo após limpeza/desativação
    try:
        await db.execute("SELECT memory_epoch FROM user_profiles LIMIT 1")
    except (sqlite3.OperationalError, aiosqlite.OperationalError):
        try:
            await db.execute("ALTER TABLE user_profiles ADD COLUMN memory_epoch INTEGER DEFAULT 0")
            await db.commit()
        except Exception as e:
            logger.error("[database migration] erro ao adicionar memory_epoch em user_profiles: %s", e)

    # 4. Registro compacto de progresso por tarefa/conversa em Projetos (P1)
    try:
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS project_task_progress (
                id                   TEXT PRIMARY KEY,
                user_id              TEXT NOT NULL,
                project_id           TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                conversation_id      TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
                task_title           TEXT DEFAULT '',
                goal                 TEXT DEFAULT '',
                last_confirmed_step  TEXT DEFAULT '',
                relevant_decision    TEXT DEFAULT '',
                pending_item         TEXT DEFAULT '',
                source_message_ids   TEXT DEFAULT '[]',
                source_hash          TEXT DEFAULT '',
                invalidated_at       TEXT,
                updated_at           TEXT DEFAULT (datetime('now')),
                UNIQUE(project_id, conversation_id)
            )
            """
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_proj_task_prog_proj ON project_task_progress(project_id, user_id, updated_at DESC)"
        )
        await db.commit()
    except Exception as e:
        logger.error("[database migration] erro ao criar project_task_progress: %s", e)


async def _migrate_deep_research_schema(db: aiosqlite.Connection) -> None:
    """Migração incremental da pesquisa aprofundada (corte 04A).

    A tabela nasce completa numa única migração porque é nova; os índices são
    criados depois da tabela. ``conversation_id``/``project_id`` são referências
    lógicas sem FK: a autorização do job é o ``user_id`` e precisa sobreviver à
    remoção da conversa/projeto associado durante a execução.
    """
    try:
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS deep_research_jobs (
                id                    TEXT PRIMARY KEY,
                user_id               TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                conversation_id       TEXT,
                project_id            TEXT,
                objective             TEXT NOT NULL,
                questions_json        TEXT NOT NULL DEFAULT '[]',
                scope                 TEXT NOT NULL DEFAULT '',
                allowed_domains_json  TEXT NOT NULL DEFAULT '[]',
                status                TEXT NOT NULL DEFAULT 'draft'
                                      CHECK (status IN ('draft', 'queued', 'running', 'completed', 'partial', 'failed', 'cancelled')),
                status_reason         TEXT,
                plan_revision         INTEGER NOT NULL DEFAULT 1,
                frozen_plan_json      TEXT,
                frozen_config_json    TEXT,
                idempotency_key       TEXT,
                lease_owner           TEXT,
                lease_expires_at      TEXT,
                attempts              INTEGER NOT NULL DEFAULT 0,
                rounds_used           INTEGER NOT NULL DEFAULT 0,
                queries_used          INTEGER NOT NULL DEFAULT 0,
                urls_used             INTEGER NOT NULL DEFAULT 0,
                model_calls_used      INTEGER NOT NULL DEFAULT 0,
                tokens_used           INTEGER NOT NULL DEFAULT 0,
                progress_json         TEXT,
                result_json           TEXT,
                error_code            TEXT,
                started_at            TEXT,
                deadline_at           TEXT,
                created_at            TEXT DEFAULT (datetime('now')),
                updated_at            TEXT DEFAULT (datetime('now')),
                completed_at          TEXT,
                cancelled_at          TEXT
            )
            """
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_deep_research_user_status "
            "ON deep_research_jobs(user_id, status, updated_at DESC)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_deep_research_claim "
            "ON deep_research_jobs(status, deadline_at, created_at)"
        )
        await db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_deep_research_user_idempotency "
            "ON deep_research_jobs(user_id, idempotency_key) "
            "WHERE idempotency_key IS NOT NULL"
        )
        await db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_deep_research_one_active_user "
            "ON deep_research_jobs(user_id) "
            "WHERE status IN ('queued', 'running')"
        )
        await db.commit()
    except Exception as e:
        logger.error("[database migration] erro ao criar deep_research_jobs: %s", e)


async def seed_reasoning_controls(db: aiosqlite.Connection) -> int:
    """Classifica modelos unset e recalcula linhas family quando a taxonomia mudou.

    Não toca reasoning_control_source = 'admin'.
    """
    from backend.reasoning.families import resolve_family
    updated = 0
    try:
        async with db.execute(
            """SELECT id, provider_id, name, reasoning_control, reasoning_levels,
                      reasoning_default, reasoning_control_source
               FROM models
               WHERE reasoning_control_source IS NULL
                  OR reasoning_control_source IN ('unset', 'family')"""
        ) as cur:
            rows = await cur.fetchall()

        for mid, pid, mname, ctrl, levels, default, source in rows:
            spec = resolve_family(pid, mname)
            levels_json = json.dumps(spec.levels) if spec.levels else None
            if source == "family" and _reasoning_row_matches(ctrl, levels, default, spec.control, levels_json, spec.default):
                continue
            await db.execute(
                """UPDATE models
                   SET reasoning_control = ?,
                       reasoning_levels = ?,
                       reasoning_default = ?,
                       reasoning_control_source = 'family'
                   WHERE id = ?
                     AND (reasoning_control_source IS NULL
                          OR reasoning_control_source IN ('unset', 'family'))""",
                (spec.control, levels_json, spec.default, mid),
            )
            updated += 1

        if updated > 0:
            await db.commit()
            logger.info("Seed de reasoning controls aplicado a %d modelos.", updated)
    except Exception as e:
        logger.error("Erro ao aplicar seed_reasoning_controls:", exc_info=e)
    return updated


def _reasoning_row_matches(ctrl, levels, default, want_ctrl, want_levels, want_default) -> bool:
    def norm_levels(raw):
        if raw is None or raw == "" or raw == "[]" or raw == "null":
            return None
        if isinstance(raw, str):
            try:
                parsed = json.loads(raw)
            except (TypeError, ValueError):
                return raw
            if not parsed:
                return None
            return json.dumps(parsed)
        return raw

    def norm_default(raw):
        return None if raw is None or raw == "" else raw

    return (
        (ctrl or "none") == want_ctrl
        and norm_levels(levels) == norm_levels(want_levels)
        and norm_default(default) == norm_default(want_default)
    )


MEMORY_CATEGORIES = ('professional', 'personal', 'project', 'preference', 'identity', 'tech')

# Predicado único de apresentação para fatos ativos (T1.3)
ACTIVE_MEMORY_FACT_SQL = "is_active = 1 AND COALESCE(NULLIF(status, ''), 'active') = 'active'"

# Max chars (~tokens x4) to inject into system prompt from memory block
MEMORY_INJECT_MAX_CHARS = 4000

# Max number of facts to fetch for injection (top-K by confidence + recency)
MEMORY_INJECT_LIMIT = 30


def _effective_fact_scope(row: dict) -> tuple[str, str | None]:
    """Resolve o escopo efetivo (scope, project_id) tratando origem legada/ambígua conservadoramente."""
    if int(row.get("scope_verified") or 0) == 1:
        sc = (row.get("scope") or "global").strip().lower()
        pid = row.get("project_id") or None
        if sc == "project" and not pid:
            return "unknown", None
        if sc not in ("global", "project", "unknown"):
            return "unknown", None
        return sc, pid if sc == "project" else None

    c_proj_id = row.get("c_project_id")
    if c_proj_id:
        return "project", str(c_proj_id)
    src_conv = (row.get("source_conv_id") or "").strip()
    if src_conv and not row.get("conv_exists"):
        return "unknown", None
    key_l = (row.get("fact_key") or "").strip().lower()
    if (row.get("c_project_tag") or "").strip() or row.get("category") == "project" or key_l.startswith("project."):
        return "unknown", None
    return "global", None


_PT_STOPWORDS = frozenset({
    "a", "o", "as", "os", "um", "uma", "uns", "umas", "de", "da", "do", "das", "dos",
    "em", "no", "na", "nos", "nas", "por", "para", "com", "sem", "sob", "que", "se",
    "e", "ou", "ao", "aos", "à", "às", "como", "qual", "quais", "meu", "minha",
    "meus", "minhas", "seu", "sua", "este", "esta", "isso", "isto", "aquilo",
    "the", "and", "or", "for", "with", "in", "on", "at", "to", "of", "is", "are",
})


def _normalize_search_tokens(text: str) -> set[str]:
    """Extrai tokens normalizados (sem acento, minúsculos e radicais curtos PT/EN)."""
    import re
    import unicodedata

    if not text:
        return set()
    decomposed = unicodedata.normalize("NFD", text.lower())
    clean = "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")
    raw_words = re.findall(r"[a-z0-9]{2,}", clean)
    tokens: set[str] = set()
    for w in raw_words:
        if w in _PT_STOPWORDS:
            continue
        tokens.add(w)
        # Normalização leve para flexões PT (tabelas/tabela, curtas/curto, formatação/formatar)
        if len(w) >= 5:
            stem = w
            for suf in ("coes", "sao", "mente", "ando", "endo", "indo", "ares", "eres", "ires", "ados", "idas", "adas", "es", "as", "os", "s"):
                if stem.endswith(suf) and len(stem) - len(suf) >= 4:
                    stem = stem[: -len(suf)]
                    break
            tokens.add(stem)
            if len(stem) >= 6:
                tokens.add(stem[:5])
    return tokens


async def get_user_memory(
    user_id: str,
    limit: int = MEMORY_INJECT_LIMIT,
    active_only: bool = False,
    status: str = None,
    *,
    scope: str | None = None,
    project_id: str | None = None,
) -> list[dict]:
    """Returns up to `limit` memory facts ordered by confidence desc, updated_at desc."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        params: list[Any] = [user_id]
        clauses = ["m.user_id = ?"]
        if status:
            clauses.append("m.status = ?")
            params.append(status)
        elif active_only:
            clauses.append("m.is_active = 1")
        if scope:
            clauses.append("COALESCE(m.scope, 'global') = ?")
            params.append(scope)
        if project_id:
            clauses.append("m.project_id = ?")
            params.append(project_id)
        where = " AND ".join(clauses)
        params.append(limit)
        try:
            async with db.execute(
                f"""SELECT m.id, m.category, m.fact, m.fact_key, m.source_conv_id, m.confidence,
                           m.is_pinned, m.is_active, m.status, m.superseded_by_id, m.source_dream_id,
                           m.consolidated_at, m.version, m.created_at, m.updated_at,
                           m.scope, m.project_id, m.scope_verified,
                           c.id AS conv_exists, c.project_id AS c_project_id, c.project_tag AS c_project_tag,
                           p.name AS project_name, p.archived AS project_archived
                    FROM user_memory m
                    LEFT JOIN conversations c ON c.id = m.source_conv_id AND c.user_id = m.user_id
                    LEFT JOIN projects p ON p.id = COALESCE(m.project_id, c.project_id) AND p.user_id = m.user_id
                    WHERE {where}
                    ORDER BY m.is_pinned DESC, m.confidence DESC, m.updated_at DESC
                    LIMIT ?""",
                params,
            ) as cur:
                rows = [dict(r) for r in await cur.fetchall()]
        except Exception:
            async with db.execute(
                f"""SELECT m.id, m.category, m.fact, m.fact_key, m.source_conv_id, m.confidence,
                           m.is_pinned, m.is_active, m.status, m.superseded_by_id, m.source_dream_id,
                           m.consolidated_at, m.version, m.created_at, m.updated_at
                    FROM user_memory m
                    WHERE {where}
                    ORDER BY m.is_pinned DESC, m.confidence DESC, m.updated_at DESC
                    LIMIT ?""",
                params,
            ) as cur:
                rows = [dict(r) for r in await cur.fetchall()]

        out = []
        for r in rows:
            eff_scope, eff_pid = _effective_fact_scope(r)
            r["scope"] = eff_scope
            r["project_id"] = eff_pid
            r.pop("conv_exists", None)
            r.pop("c_project_id", None)
            r.pop("c_project_tag", None)
            out.append(r)
        return out


def _try_embed_fact(text: str):
    """Optional embedding via cache manager embedder (fastembed)."""
    try:
        from backend.cache.manager import _embed_text
        return _embed_text(text or "")
    except Exception:
        return None


async def _resolve_fact_scope_for_write(
    db: aiosqlite.Connection,
    user_id: str,
    category: str,
    fact_key: str | None,
    source_conv_id: str | None,
    scope: str | None,
    project_id: str | None,
) -> tuple[str, str | None, int]:
    """Determina (scope, project_id, scope_verified) canônico ao persistir um fato."""
    key_l = (fact_key or "").strip().lower()
    if project_id:
        async with db.execute(
            "SELECT id FROM projects WHERE id = ? AND user_id = ?",
            (project_id, user_id),
        ) as cur:
            prow = await cur.fetchone()
        if prow:
            return "project", project_id, 1
        return "unknown", None, 1

    if scope == "unknown":
        return "unknown", None, 1
    if scope == "global":
        if category == "project" or key_l.startswith("project."):
            if source_conv_id:
                async with db.execute(
                    "SELECT project_id FROM conversations WHERE id = ? AND user_id = ?",
                    (source_conv_id, user_id),
                ) as cur:
                    crow = await cur.fetchone()
                if crow and crow[0]:
                    return "project", crow[0], 1
            return "unknown", None, 1
        return "global", None, 1

    if source_conv_id:
        async with db.execute(
            "SELECT project_id, project_tag FROM conversations WHERE id = ? AND user_id = ?",
            (source_conv_id, user_id),
        ) as cur:
            crow = await cur.fetchone()
        if not crow:
            return "unknown", None, 1
        c_pid, c_ptag = crow[0], crow[1]
        if c_pid:
            return "project", c_pid, 1
        if (c_ptag or "").strip() or category == "project" or key_l.startswith("project."):
            return "unknown", None, 1
        return "global", None, 1

    if scope == "project":
        return "unknown", None, 1
    if category == "project" or key_l.startswith("project."):
        return "unknown", None, 1
    return "global", None, 1


async def add_memory_fact(
    user_id: str,
    category: str,
    fact: str,
    fact_key: str = None,
    source_conv_id: str = None,
    confidence: float = 1.0,
    *,
    scope: str | None = None,
    project_id: str | None = None,
) -> str:
    """Upserts a memory fact scoped by (user_id, scope, project_id). Same fact_key can coexist across projects."""
    import uuid
    from backend.memory_sanitize import sanitize_memory_text
    fact, drop_secret = sanitize_memory_text(fact)
    if drop_secret or not fact.strip():
        logger.warning("[Security] add_memory_fact: Fato descartado por conter apenas segredos/credenciais.")
        return ""

    emb = _try_embed_fact(fact)
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("PRAGMA busy_timeout = 10000;")
        eff_scope, eff_project_id, eff_verified = await _resolve_fact_scope_for_write(
            db, user_id, category, fact_key, source_conv_id, scope, project_id
        )
        eff_pid_key = eff_project_id or ""

        # 1. Try to match by fact_key within the same scope (project vs global)
        if fact_key:
            try:
                async with db.execute(
                    """SELECT id FROM user_memory
                       WHERE user_id = ? AND fact_key = ? AND is_active = 1
                         AND COALESCE(scope, 'global') = ?
                         AND COALESCE(project_id, '') = ?""",
                    (user_id, fact_key, eff_scope, eff_pid_key),
                ) as cur:
                    existing = await cur.fetchone()
            except Exception:
                async with db.execute(
                    "SELECT id FROM user_memory WHERE user_id = ? AND fact_key = ? AND is_active = 1",
                    (user_id, fact_key),
                ) as cur:
                    existing = await cur.fetchone()
            if existing:
                if emb is not None:
                    await db.execute(
                        """UPDATE user_memory
                           SET fact = ?, category = ?, confidence = MAX(confidence, ?),
                               source_conv_id = ?, scope = ?, project_id = ?, scope_verified = ?,
                               version = COALESCE(version, 1) + 1,
                               embedding = ?, status = 'active', is_active = 1,
                               updated_at = datetime('now')
                           WHERE id = ?""",
                        (fact, category, confidence, source_conv_id, eff_scope, eff_project_id, eff_verified, emb, existing[0]),
                    )
                else:
                    await db.execute(
                        """UPDATE user_memory
                           SET fact = ?, category = ?, confidence = MAX(confidence, ?),
                               source_conv_id = ?, scope = ?, project_id = ?, scope_verified = ?,
                               version = COALESCE(version, 1) + 1,
                               status = 'active', is_active = 1,
                               updated_at = datetime('now')
                           WHERE id = ?""",
                        (fact, category, confidence, source_conv_id, eff_scope, eff_project_id, eff_verified, existing[0]),
                    )
                await db.commit()
                return existing[0]

        # 2. Fallback: avoid exact text duplicates within the same scope
        try:
            async with db.execute(
                """SELECT id FROM user_memory
                   WHERE user_id = ? AND fact = ? AND is_active = 1
                     AND COALESCE(scope, 'global') = ?
                     AND COALESCE(project_id, '') = ?""",
                (user_id, fact, eff_scope, eff_pid_key),
            ) as cur:
                dup = await cur.fetchone()
        except Exception:
            async with db.execute(
                "SELECT id FROM user_memory WHERE user_id = ? AND fact = ? AND is_active = 1",
                (user_id, fact),
            ) as cur:
                dup = await cur.fetchone()
        if dup:
            if fact_key or emb is not None:
                if emb is not None and fact_key:
                    await db.execute(
                        "UPDATE user_memory SET fact_key = ?, embedding = ?, scope = ?, project_id = ?, scope_verified = ?, status = 'active', is_active = 1, updated_at = datetime('now') WHERE id = ?",
                        (fact_key, emb, eff_scope, eff_project_id, eff_verified, dup[0]),
                    )
                elif emb is not None:
                    await db.execute(
                        "UPDATE user_memory SET embedding = ?, scope = ?, project_id = ?, scope_verified = ?, status = 'active', is_active = 1, updated_at = datetime('now') WHERE id = ?",
                        (emb, eff_scope, eff_project_id, eff_verified, dup[0]),
                    )
                else:
                    await db.execute(
                        "UPDATE user_memory SET fact_key = ?, scope = ?, project_id = ?, scope_verified = ?, status = 'active', is_active = 1, updated_at = datetime('now') WHERE id = ?",
                        (fact_key, eff_scope, eff_project_id, eff_verified, dup[0]),
                    )
                await db.commit()
            return dup[0]

        # 3. Insert new fact — no artificial cap; memory grows without deletion
        async with db.execute(
            "SELECT COUNT(*) FROM user_memory WHERE user_id = ? AND is_active = 1", (user_id,)
        ) as cur:
            (count,) = await cur.fetchone()
        if count > 50000:
            logger.warning("[Memory] user %s exceeds 50k active facts — consider manual cleanup", user_id)

        fact_id = str(uuid.uuid4())
        try:
            await db.execute(
                """INSERT INTO user_memory
                   (id, user_id, category, fact, fact_key, scope, project_id, scope_verified,
                    source_conv_id, confidence, is_active, status, embedding)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 'active', ?)""",
                (fact_id, user_id, category, fact, fact_key, eff_scope, eff_project_id, eff_verified,
                 source_conv_id, confidence, emb),
            )
        except Exception:
            await db.execute(
                """INSERT INTO user_memory
                   (id, user_id, category, fact, fact_key, source_conv_id, confidence, is_active, status, embedding)
                   VALUES (?, ?, ?, ?, ?, ?, ?, 1, 'active', ?)""",
                (fact_id, user_id, category, fact, fact_key, source_conv_id, confidence, emb),
            )
        await db.commit()
        return fact_id


async def set_memory_fact_pinned(user_id: str, fact_id: str, pinned: bool) -> bool:
    """Pin/unpin a fact belonging to user. Returns True if updated."""
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT id FROM user_memory WHERE id = ? AND user_id = ?",
            (fact_id, user_id),
        ) as cur:
            row = await cur.fetchone()
        if not row:
            return False
        await db.execute(
            "UPDATE user_memory SET is_pinned = ?, updated_at = datetime('now') WHERE id = ?",
            (1 if pinned else 0, fact_id),
        )
        await db.commit()
    try:
        from backend.cache.manager import cache_manager
        await cache_manager.invalidate_user_cache(user_id)
    except Exception:
        pass
    return True


_CONTINUATION_ELLIPTICAL_RE = re.compile(
    r"(?:^|\b)(?:continu(?:e|a|ar)|prossig(?:a|uir)|retom(?:e|ar)|e\s+a[ií]|"
    r"e\s+(?:agora|sobre\s+aquilo|o\s+que\s+falta|qual\s+era)|como\s+ficou|"
    r"de\s+onde\s+paramos|pr[oó]ximo\s+passo|next\s+step|what\s+next|keep\s+going)(?:\b|$)",
    re.IGNORECASE,
)


def is_continuation_or_elliptical_query(query_text: str) -> bool:
    clean = (query_text or "").strip()
    if not clean:
        return False
    if _CONTINUATION_ELLIPTICAL_RE.search(clean):
        return True
    toks = _normalize_search_tokens(clean)
    return len(clean) <= 28 and len(toks) <= 2 and any(
        w in clean.lower() for w in ("aquilo", "isso", "disso", "mesmo", "pendente", "pendência", "pendencia")
    )


async def get_relevant_memory(
    user_id: str,
    query_text: str,
    limit: int = MEMORY_INJECT_LIMIT,
    request_context: Optional[Any] = None,
    *,
    project_id: Optional[str] = None,
    include_global: bool = True,
    recent_context: Optional[str] = None,
    intent_budget: Optional[int] = None,
) -> list[dict]:
    """
    Busca Híbrida Avançada (FTS5 BM25 + Vetorial FastEmbed + Recency Decay) com
    isolamento estrito por projeto (project_id) e limiar de relevância calibrado.
    Fatos fixados (is_pinned = 1) dentro do escopo elegível são priorizados no topo.
    """
    import asyncio
    import re
    from datetime import datetime

    search_text = (query_text or "").strip()
    if recent_context and is_continuation_or_elliptical_query(search_text):
        search_text = f"{search_text} {recent_context.strip()[:1200]}".strip()

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("PRAGMA busy_timeout = 10000;")
        db.row_factory = aiosqlite.Row

        try:
            async with db.execute(
                f"""SELECT m.rowid, m.id, m.category, m.fact, m.fact_key, m.source_conv_id,
                           m.confidence, m.is_pinned, m.is_active, m.updated_at, m.embedding,
                           COALESCE(m.version, 1) AS version,
                           m.scope, m.project_id, m.scope_verified,
                           c.id AS conv_exists, c.project_id AS c_project_id, c.project_tag AS c_project_tag
                    FROM user_memory m
                    LEFT JOIN conversations c ON c.id = m.source_conv_id AND c.user_id = m.user_id
                    WHERE m.user_id = ? AND {ACTIVE_MEMORY_FACT_SQL.replace('is_active', 'm.is_active').replace('status', 'm.status')}""",
                (user_id,),
            ) as cur:
                raw_rows = [dict(r) for r in await cur.fetchall()]
        except Exception:
            try:
                async with db.execute(
                    """SELECT rowid, id, category, fact, fact_key, source_conv_id, confidence,
                              is_pinned, is_active, updated_at, COALESCE(version, 1) AS version,
                              scope, project_id, scope_verified
                       FROM user_memory
                       WHERE user_id = ? AND is_active = 1""",
                    (user_id,),
                ) as cur:
                    raw_rows = [dict(r) for r in await cur.fetchall()]
            except Exception:
                async with db.execute(
                    """SELECT rowid, id, category, fact, fact_key, source_conv_id, confidence,
                              is_pinned, is_active, updated_at
                       FROM user_memory
                       WHERE user_id = ? AND is_active = 1""",
                    (user_id,),
                ) as cur:
                    raw_rows = [dict(r) for r in await cur.fetchall()]

        # Restrição de escopo ANTES de pontuar/selecionar candidatos
        rows = []
        for r in raw_rows:
            eff_scope, eff_pid = _effective_fact_scope(r)
            if eff_scope == "unknown":
                continue
            if eff_scope == "project":
                if not project_id or eff_pid != project_id:
                    continue
            elif eff_scope == "global":
                if not include_global:
                    continue
            r["scope"] = eff_scope
            r["project_id"] = eff_pid
            r.pop("conv_exists", None)
            r.pop("c_project_id", None)
            r.pop("c_project_tag", None)
            rows.append(r)

        if not rows:
            return []

        # 1. Consulta FTS5 para pontuação textual BM25
        bm25_scores: dict[int, float] = {}
        if search_text:
            tokens = re.findall(r"\b[\w-]+\b", search_text)
            clean_tokens = [t.replace("-", "") for t in tokens if len(t) >= 2 and t.lower() not in _PT_STOPWORDS][:10]
            if clean_tokens:
                fts_query = " OR ".join(f'"{c}"' for c in clean_tokens if c)
                try:
                    async with db.execute(
                        """SELECT rowid, bm25(user_memory_fts)
                           FROM user_memory_fts
                           WHERE user_memory_fts MATCH ?
                           LIMIT 100""",
                        (fts_query,),
                    ) as fts_cur:
                        for rowid_val, bm_val in await fts_cur.fetchall():
                            if bm_val is not None:
                                pos_bm = max(0.0, -float(bm_val))
                                bm25_scores[rowid_val] = min(1.0, pos_bm / (1.0 + pos_bm))
                except Exception as fe:
                    logger.debug("[get_relevant_memory] FTS5 query bypass: %s", type(fe).__name__)

    pinned = [r for r in rows if r.get("is_pinned")]
    unpinned = [r for r in rows if not r.get("is_pinned")]

    # 2. Embed query (opcional via FastEmbed ou reutilizado via RequestContext)
    query_blob = None
    _embed_text = _blob_to_embedding = _cosine_similarity = None
    _HAS_NUMPY = False
    try:
        from backend.cache.manager import (
            _embed_text as _et,
            _blob_to_embedding as _b2e,
            _cosine_similarity as _cos,
            _HAS_NUMPY as _hn,
        )
        _embed_text, _blob_to_embedding, _cosine_similarity, _HAS_NUMPY = _et, _b2e, _cos, _hn
    except Exception:
        pass

    if search_text and _HAS_NUMPY:
        if request_context and hasattr(request_context, "get_embedding"):
            query_blob = await request_context.get_embedding(search_text)
        elif _embed_text:
            loop = asyncio.get_event_loop()
            try:
                query_blob = await loop.run_in_executor(None, _embed_text, search_text[:2000])
            except Exception:
                query_blob = None

    now = datetime.utcnow()
    q_tokens = _normalize_search_tokens(search_text)

    if unpinned:
        qvec = _blob_to_embedding(query_blob) if (query_blob is not None and _blob_to_embedding) else None
        scored = []
        for r in unpinned:
            # Similaridade vetorial
            sim = 0.0
            emb = r.get("embedding")
            if qvec is not None and emb and _cosine_similarity and _blob_to_embedding:
                try:
                    sim = max(0.0, float(_cosine_similarity(qvec, _blob_to_embedding(emb))))
                except Exception:
                    sim = 0.0

            # Pontuação textual BM25 + sobreposição normalizada de tokens/radicais
            rowid_val = r.get("rowid")
            bm_score = bm25_scores.get(rowid_val, 0.0)
            if bm_score == 0.0 and q_tokens:
                fact_tokens = _normalize_search_tokens(
                    f"{r.get('fact') or ''} {(r.get('fact_key') or '').replace('.', ' ').replace('_', ' ')}"
                )
                overlap = q_tokens & fact_tokens
                if overlap:
                    bm_score = min(1.0, len(overlap) / max(1.0, min(len(q_tokens), 4)))

            # Recency decay (desempate suave — nunca admite distratores irrelevantes quando há query não-elíptica)
            updated = r.get("updated_at") or ""
            if updated:
                try:
                    dt = datetime.fromisoformat(updated.replace("Z", "+00:00"))
                    delta_days = max(0.0, (now - dt.replace(tzinfo=None)).total_seconds() / 86400.0)
                    recency = 1.0 / (1.0 + 0.005 * delta_days)
                except Exception:
                    recency = 0.5
            else:
                recency = 0.5

            if search_text:
                if qvec is not None:
                    if bm_score <= 0.0 and sim < 0.42:
                        continue
                    score = 0.50 * sim + 0.35 * bm_score + 0.15 * recency
                else:
                    if bm_score <= 0.0:
                        continue
                    score = 0.70 * bm_score + 0.30 * recency
            else:
                score = recency

            scored.append((score, int(rowid_val or 0), r))

        scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
        ranked = [r for _, _rid, r in scored]
    else:
        ranked = []

    effective_limit = min(limit, max(len(pinned), int(intent_budget))) if intent_budget else limit

    # Merge: todos os pinned do escopo + unpinned relevantes até o effective_limit
    seen = set()
    result = []
    for r in pinned + ranked:
        rid = r.get("id")
        if rid in seen:
            continue
        seen.add(rid)
        r_copy = dict(r)
        r_copy.pop("embedding", None)
        r_copy.pop("rowid", None)
        result.append(r_copy)
        if len(result) >= effective_limit:
            break

    return result


async def deactivate_memory_by_key(
    user_id: str,
    fact_key: str,
    *,
    scope: str | None = None,
    project_id: str | None = None,
) -> None:
    """Soft-deletes a memory fact by fact_key within the target scope.

    Escopo ``unknown`` (ou ``project`` sem ``project_id``) não desativa nada:
    sem fronteira conhecida, desativar por chave apagaria fatos homônimos de
    outros projetos/global (etapa 03). ``scope=None`` mantém o legado.
    """
    if not fact_key:
        return
    if scope == "unknown" or (scope == "project" and not project_id):
        return
    async with aiosqlite.connect(DB_PATH) as db:
        if scope == "project" and project_id:
            await db.execute(
                """UPDATE user_memory SET is_active = 0, status = 'archived', updated_at = datetime('now')
                   WHERE user_id = ? AND fact_key = ? AND COALESCE(scope, 'global') = 'project' AND project_id = ?""",
                (user_id, fact_key, project_id),
            )
        elif scope == "global":
            await db.execute(
                """UPDATE user_memory SET is_active = 0, status = 'archived', updated_at = datetime('now')
                   WHERE user_id = ? AND fact_key = ? AND COALESCE(scope, 'global') = 'global' AND project_id IS NULL""",
                (user_id, fact_key),
            )
        else:
            await db.execute(
                "UPDATE user_memory SET is_active = 0, status = 'archived', updated_at = datetime('now') WHERE user_id = ? AND fact_key = ?",
                (user_id, fact_key),
            )
        await db.commit()


async def _invalidate_memory_derivatives(user_id: str) -> None:
    """Atualiza resumos rolling e invalida o cache do usuário após mudança em fatos."""
    try:
        from backend.memory import refresh_memory_summaries
        await refresh_memory_summaries(user_id, use_llm=False)
    except Exception:
        pass
    try:
        from backend.cache.manager import cache_manager
        await cache_manager.invalidate_user_cache(user_id)
    except Exception:
        pass


async def delete_memory_fact(fact_id: str, user_id: str = None) -> bool:
    """Hard-delete a single fact by ID. If user_id is provided, only deletes
    if the fact belongs to that user (prevents IDOR). Returns True if deleted."""
    owner_id = user_id
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT user_id FROM user_memory WHERE id = ?",
            (fact_id,),
        ) as cur:
            row = await cur.fetchone()
        if not row:
            return False
        if user_id is not None and row[0] != user_id:
            return False
        owner_id = row[0]
        await db.execute("DELETE FROM user_memory WHERE id = ?", (fact_id,))
        await db.commit()
    if owner_id:
        await _invalidate_memory_derivatives(owner_id)
    return True


async def clear_all_memory_summaries(user_id: str) -> int:
    """Hard-deletes all rolling summaries (global + project) for a user."""
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "DELETE FROM user_memory_summaries WHERE user_id = ?",
            (user_id,),
        )
        await db.commit()
        return cur.rowcount if cur.rowcount is not None else 0


async def clear_all_memory(user_id: str) -> None:
    """
    Esquecer tudo (LGPD): soft-delete/archive de todos os fatos,
    apaga snapshots de memória, resumos rolling, marca dream_logs como 'purged_by_user'
    e invalida jobs de extração pendentes/em voo.
    """
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE user_memory SET is_active = 0, status = 'archived', updated_at = datetime('now') WHERE user_id = ?",
            (user_id,),
        )
        await db.execute(
            "DELETE FROM memory_snapshots WHERE user_id = ?",
            (user_id,),
        )
        await db.execute(
            "DELETE FROM user_memory_summaries WHERE user_id = ?",
            (user_id,),
        )
        await db.execute(
            "UPDATE dream_logs SET status = 'purged_by_user' WHERE user_id = ?",
            (user_id,),
        )
        try:
            await db.execute(
                """INSERT INTO user_profiles (user_id, memory_epoch, updated_at)
                   VALUES (?, 1, datetime('now'))
                   ON CONFLICT(user_id) DO UPDATE SET
                     memory_epoch = COALESCE(user_profiles.memory_epoch, 0) + 1,
                     updated_at = datetime('now')""",
                (user_id,),
            )
        except (sqlite3.OperationalError, aiosqlite.OperationalError):
            pass
        try:
            await db.execute(
                """UPDATE background_jobs
                   SET status = 'cancelled',
                       invalidated_at = datetime('now'),
                       last_error_code = 'memory_cleared',
                       updated_at = datetime('now')
                   WHERE user_id = ? AND job_type = 'memory_extract' AND status IN ('pending', 'running')""",
                (user_id,),
            )
        except (sqlite3.OperationalError, aiosqlite.OperationalError):
            pass
        await db.commit()
    try:
        from backend.cache.manager import cache_manager
        await cache_manager.invalidate_user_cache(user_id)
    except Exception:
        pass


async def get_memory_stats(user_id: str) -> dict:
    """Local metrics for memory dashboard with Dream telemetries (Phase D & Dream, T1.3 unified predicate)."""
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            f"""SELECT
                    COUNT(*) AS total_facts,
                    COALESCE(SUM(CASE WHEN {ACTIVE_MEMORY_FACT_SQL} THEN 1 ELSE 0 END), 0) AS active_facts,
                    COALESCE(SUM(CASE WHEN is_pinned = 1 AND {ACTIVE_MEMORY_FACT_SQL} THEN 1 ELSE 0 END), 0) AS pinned_facts,
                    COALESCE(SUM(CASE WHEN source_dream_id IS NOT NULL THEN 1 ELSE 0 END), 0) AS consolidated_facts,
                    COALESCE(SUM(LENGTH(fact)), 0) AS total_fact_chars,
                    MAX(CASE WHEN {ACTIVE_MEMORY_FACT_SQL} THEN updated_at ELSE NULL END) AS last_fact_update
                FROM user_memory
                WHERE user_id = ?""",
            (user_id,),
        ) as cur:
            agg_row = await cur.fetchone()
        total_facts = int(agg_row[0] or 0) if agg_row else 0
        active_facts = int(agg_row[1] or 0) if agg_row else 0
        inactive_facts = max(0, total_facts - active_facts)
        pinned_facts = int(agg_row[2] or 0) if agg_row else 0
        consolidated_facts = int(agg_row[3] or 0) if agg_row else 0
        txt_len = int(agg_row[4] or 0) if agg_row else 0
        last_fact_update = agg_row[5] if agg_row else None
        kb_estimate = round((txt_len + total_facts * 650) / 1024, 1)

        async with db.execute(
            f"""SELECT category, COUNT(*) FROM user_memory
                WHERE user_id = ? AND {ACTIVE_MEMORY_FACT_SQL}
                GROUP BY category""",
            (user_id,),
        ) as cur:
            by_category = {row[0]: row[1] for row in await cur.fetchall()}
        async with db.execute(
            "SELECT COUNT(*) FROM user_memory_summaries WHERE user_id = ?",
            (user_id,),
        ) as cur:
            (summaries_count,) = await cur.fetchone()

        # Dream history telemetry
        async with db.execute(
            "SELECT COUNT(*), MAX(created_at) FROM dream_logs WHERE user_id = ? AND status = 'success'",
            (user_id,),
        ) as cur:
            dream_row = await cur.fetchone()
            dream_count = dream_row[0] if dream_row else 0
            last_dream_at = dream_row[1] if dream_row else None

        async with db.execute(
            "SELECT value FROM meta WHERE key = ?",
            (f"memory_extractions_total_{user_id}",),
        ) as cur:
            row = await cur.fetchone()
            extractions_total = int(row[0]) if row and str(row[0]).isdigit() else 0
        async with db.execute(
            "SELECT value FROM meta WHERE key = ?",
            (f"memory_extractions_day_{user_id}",),
        ) as cur:
            row = await cur.fetchone()
            day_raw = row[0] if row else None
        extractions_today = 0
        extractions_day_date = None
        if day_raw and "|" in day_raw:
            extractions_day_date, count_s = day_raw.split("|", 1)
            try:
                extractions_today = int(count_s)
            except ValueError:
                extractions_today = 0
        from datetime import datetime, timezone
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if extractions_day_date != today:
            extractions_today = 0

    return {
        "total_facts": total_facts,
        "active_facts": active_facts,
        "inactive_facts": inactive_facts,
        "pinned_facts": pinned_facts,
        "consolidated_facts": consolidated_facts,
        "kb_estimate": kb_estimate or 0.0,
        "dream_count": dream_count or 0,
        "last_dream_at": last_dream_at,
        "by_category": by_category,
        "summaries_count": summaries_count or 0,
        "last_fact_update": last_fact_update,
        "extractions_total": extractions_total,
        "extractions_today": extractions_today,
    }


# =========================================================
# DREAM MEMORY METHODS (Snapshots, Lineage, Rollback, Edit)
# =========================================================

async def create_memory_snapshot(user_id: str, trigger_type: str) -> tuple[str, str]:
    """
    Serializes active memory facts into JSON, computes SHA-256 hash and saves to memory_snapshots.
    Returns (snapshot_id, snapshot_hash).
    Retains up to 7 most recent snapshots per user, purging older ones.
    """
    import uuid
    import hashlib
    import json

    snapshot_id = str(uuid.uuid4())
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT id, category, fact, fact_key, confidence, is_pinned, is_active, status,
                      superseded_by_id, source_dream_id, consolidated_at, version, created_at, updated_at
               FROM user_memory
               WHERE user_id = ? AND is_active = 1
               ORDER BY id ASC""",
            (user_id,),
        ) as cur:
            rows = await cur.fetchall()

        facts_list = [dict(r) for r in rows]
        payload_str = json.dumps(facts_list, sort_keys=True, ensure_ascii=False)
        payload_hash = hashlib.sha256(payload_str.encode("utf-8")).hexdigest()

        await db.execute(
            """INSERT INTO memory_snapshots
               (id, user_id, trigger_type, facts_count, snapshot_json, snapshot_hash, is_compressed, created_at)
               VALUES (?, ?, ?, ?, ?, ?, 0, datetime('now'))""",
            (snapshot_id, user_id, trigger_type, len(facts_list), payload_str, payload_hash),
        )

        # Retention policy: keep 7 most recent snapshots per user
        await db.execute(
            """DELETE FROM memory_snapshots
               WHERE user_id = ? AND id NOT IN (
                   SELECT id FROM memory_snapshots
                   WHERE user_id = ?
                   ORDER BY created_at DESC
                   LIMIT 7
               )""",
            (user_id, user_id),
        )
        await db.commit()

    return snapshot_id, payload_hash


async def rollback_memory_snapshot(user_id: str, snapshot_id: str) -> bool:
    """
    Surgically rolls back a dream cycle based on the snapshot.
    Rules:
    1. Validates existence and SHA-256 integrity of snapshot.
    2. Reactivates facts recorded in snapshot with status='active', is_active=1, superseded_by_id=NULL.
    3. Deactivates only derived facts created by the associated dream (source_dream_id = :dream_id).
    4. Preserves any new user-created facts (source_dream_id IS NULL) added after the snapshot.
    5. Marks dream_logs as 'rolled_back'.
    6. Reconciles summaries and semantic cache fingerprint outside lock.
    """
    import hashlib
    import json

    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT id, facts_count, snapshot_json, snapshot_hash FROM memory_snapshots WHERE id = ? AND user_id = ?",
            (snapshot_id, user_id),
        ) as cur:
            snap_row = await cur.fetchone()

        if not snap_row:
            logger.warning("[Rollback] Snapshot %s não encontrado para usuário %s", snapshot_id, user_id)
            return False

        calc_hash = hashlib.sha256(snap_row["snapshot_json"].encode("utf-8")).hexdigest()
        if calc_hash != snap_row["snapshot_hash"]:
            logger.error("[Rollback] Integridade comprometida: SHA-256 do snapshot %s diverge!", snapshot_id)
            return False

        facts_data = json.loads(snap_row["snapshot_json"])

        async with db.execute(
            "SELECT id, status FROM dream_logs WHERE snapshot_id = ? AND user_id = ? ORDER BY created_at DESC LIMIT 1",
            (snapshot_id, user_id),
        ) as cur:
            dream_row = await cur.fetchone()

        dream_id = dream_row["id"] if dream_row else None

        # Flash transaction
        await db.execute("BEGIN IMMEDIATE")
        try:
            # 1. Deactivate derived facts created by this dream
            if dream_id:
                await db.execute(
                    """UPDATE user_memory
                       SET is_active = 0, status = 'archived', updated_at = datetime('now')
                       WHERE user_id = ? AND source_dream_id = ?""",
                    (user_id, dream_id),
                )

            # 2. Re-activate all facts from snapshot
            for f in facts_data:
                fid = f["id"]
                await db.execute(
                    """UPDATE user_memory
                       SET is_active = 1,
                           status = 'active',
                           superseded_by_id = NULL,
                           updated_at = datetime('now')
                       WHERE id = ? AND user_id = ?""",
                    (fid, user_id),
                )

            # 3. Update dream log status
            if dream_id:
                await db.execute(
                    "UPDATE dream_logs SET status = 'rolled_back' WHERE id = ?",
                    (dream_id,),
                )

            await db.commit()
        except Exception as e:
            await db.rollback()
            logger.error("[Rollback] Falha na transação de rollback:", exc_info=e)
            raise

    # Outside DB lock: refresh summaries outside lock
    try:
        from backend.memory import refresh_memory_summaries
        await refresh_memory_summaries(user_id, use_llm=False)
    except Exception as e:
        logger.warning("[Rollback] Erro ao recalcular resumos pós-rollback: %s", e)

    return True


async def update_memory_fact(
    user_id: str,
    fact_id: str,
    fact: str,
    category: str = None,
) -> dict:
    """
    Inline edit of an existing memory fact:
    - Validates ownership
    - Updates fact, category (if given), increments version, updates updated_at
    - Recalculates embedding
    - Returns updated dict
    """
    emb = _try_embed_fact(fact)
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT id, category, fact, version, is_active FROM user_memory WHERE id = ? AND user_id = ?",
            (fact_id, user_id),
        ) as cur:
            row = await cur.fetchone()
        if not row:
            raise ValueError("Fato não encontrado ou acesso não autorizado.")

        new_category = category if category else row["category"]
        new_version = (row["version"] or 1) + 1

        if emb is not None:
            await db.execute(
                """UPDATE user_memory
                   SET fact = ?, category = ?, version = ?, embedding = ?, updated_at = datetime('now')
                   WHERE id = ? AND user_id = ?""",
                (fact, new_category, new_version, emb, fact_id, user_id),
            )
        else:
            await db.execute(
                """UPDATE user_memory
                   SET fact = ?, category = ?, version = ?, updated_at = datetime('now')
                   WHERE id = ? AND user_id = ?""",
                (fact, new_category, new_version, fact_id, user_id),
            )
        await db.commit()

        async with db.execute(
            """SELECT id, category, fact, fact_key, confidence, is_pinned, is_active, status,
                      superseded_by_id, source_dream_id, consolidated_at, version, created_at, updated_at,
                      scope, project_id, scope_verified
               FROM user_memory WHERE id = ?""",
            (fact_id,),
        ) as cur:
            updated_row = await cur.fetchone()

    await _invalidate_memory_derivatives(user_id)

    return dict(updated_row) if updated_row else {}


async def update_memory_fact_scope(
    user_id: str,
    fact_id: str,
    scope: str,
    project_id: str | None = None,
) -> dict:
    """Altera o escopo de um fato (ex.: promover preferência para global ou vincular a um projeto)."""
    norm_scope = (scope or "").strip().lower()
    if norm_scope not in ("global", "project"):
        raise ValueError("Escopo inválido. Use 'global' ou 'project'.")

    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT id, version FROM user_memory WHERE id = ? AND user_id = ?",
            (fact_id, user_id),
        ) as cur:
            row = await cur.fetchone()
        if not row:
            raise ValueError("Fato não encontrado ou acesso não autorizado.")

        target_project_id = None
        if norm_scope == "project":
            if not project_id:
                raise ValueError("project_id é obrigatório para escopo de projeto.")
            async with db.execute(
                "SELECT id FROM projects WHERE id = ? AND user_id = ?",
                (project_id, user_id),
            ) as cur:
                prow = await cur.fetchone()
            if not prow:
                raise ValueError("Projeto não encontrado.")
            target_project_id = project_id

        new_version = (row["version"] or 1) + 1
        await db.execute(
            """UPDATE user_memory
               SET scope = ?, project_id = ?, scope_verified = 1, version = ?, updated_at = datetime('now')
               WHERE id = ? AND user_id = ?""",
            (norm_scope, target_project_id, new_version, fact_id, user_id),
        )
        await db.commit()

        async with db.execute(
            """SELECT id, category, fact, fact_key, confidence, is_pinned, is_active, status,
                      superseded_by_id, source_dream_id, consolidated_at, version, created_at, updated_at,
                      scope, project_id, scope_verified
               FROM user_memory WHERE id = ?""",
            (fact_id,),
        ) as cur:
            updated_row = await cur.fetchone()

    await _invalidate_memory_derivatives(user_id)
    return dict(updated_row) if updated_row else {}


async def list_dream_logs(user_id: str, limit: int = 20) -> list[dict]:
    """Returns recent dream logs for user, enriched with can_rollback boolean."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT id, user_id, snapshot_id, provider_id, model_id,
                      facts_before, facts_after, facts_merged, facts_superseded,
                      facts_created, facts_total_active, duration_ms, status,
                      summary_notes, error_message, interrupted_fixed, created_at
               FROM dream_logs
               WHERE user_id = ?
               ORDER BY created_at DESC
               LIMIT ?""",
            (user_id, limit),
        ) as cur:
            rows = await cur.fetchall()

        logs = [dict(r) for r in rows]
        if not logs:
            return []

        latest_success_id = None
        for log in logs:
            if log["status"] == "success":
                latest_success_id = log["id"]
                break

        snap_ids = [l["snapshot_id"] for l in logs if l.get("snapshot_id")]
        existing_snaps = set()
        if snap_ids:
            placeholders = ",".join("?" for _ in snap_ids)
            async with db.execute(
                f"SELECT id FROM memory_snapshots WHERE id IN ({placeholders})",
                snap_ids,
            ) as snap_cur:
                for srow in await snap_cur.fetchall():
                    existing_snaps.add(srow[0])

        for log in logs:
            log["can_rollback"] = bool(
                log["id"] == latest_success_id
                and log.get("snapshot_id")
                and log["snapshot_id"] in existing_snaps
            )

        return logs


async def list_memory_snapshots(user_id: str, limit: int = 10) -> list[dict]:
    """Returns memory snapshots for user."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT id, trigger_type, facts_count, snapshot_hash, is_compressed, created_at
               FROM memory_snapshots
               WHERE user_id = ?
               ORDER BY created_at DESC
               LIMIT ?""",
            (user_id, limit),
        ) as cur:
            rows = await cur.fetchall()
            return [dict(r) for r in rows]


async def record_dream_log(log_data: dict) -> str:
    """Inserts a dream_logs record."""
    import uuid
    log_id = log_data.get("id") or str(uuid.uuid4())
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """INSERT INTO dream_logs
               (id, user_id, snapshot_id, provider_id, model_id,
                facts_before, facts_after, facts_merged, facts_superseded,
                facts_created, facts_total_active, duration_ms, status,
                summary_notes, error_message, interrupted_fixed, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))""",
            (
                log_id,
                log_data["user_id"],
                log_data.get("snapshot_id"),
                log_data.get("provider_id", "auto"),
                log_data.get("model_id", "auto"),
                log_data.get("facts_before", 0),
                log_data.get("facts_after", 0),
                log_data.get("facts_merged", 0),
                log_data.get("facts_superseded", 0),
                log_data.get("facts_created", 0),
                log_data.get("facts_total_active", 0),
                log_data.get("duration_ms", 0),
                log_data.get("status", "running"),
                log_data.get("summary_notes", ""),
                log_data.get("error_message", None),
                log_data.get("interrupted_fixed", 0),
            ),
        )
        await db.commit()
    return log_id


async def update_dream_log(dream_id: str, updates: dict) -> None:
    """Updates fields of an existing dream_log record."""
    if not updates:
        return
    set_clauses = [f"{k} = ?" for k in updates.keys()]
    values = list(updates.values())
    values.append(dream_id)
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            f"UPDATE dream_logs SET {', '.join(set_clauses)} WHERE id = ?",
            values,
        )
        await db.commit()


# =========================================================
# DREAM CIRCUIT BREAKER & SCHEDULING HELPERS (T1.1)
# =========================================================

DREAM_BREAKER_THRESHOLD = 3
DREAM_BREAKER_DEFAULT_COOLDOWN_MINUTES = 60
DREAM_BREAKER_MIN_COOLDOWN_MINUTES = 1
DREAM_BREAKER_MAX_COOLDOWN_MINUTES = 1440
DREAM_BREAKER_PROBE_LEASE_SECONDS = 300


def parse_utc_timestamp(raw: Optional[str]):
    """Parse ISO-8601 or legacy SQLite UTC timestamp into timezone-aware UTC datetime."""
    from datetime import datetime, timezone

    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = None
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
            try:
                dt = datetime.strptime(s, fmt)
                break
            except ValueError:
                dt = None
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def format_utc_timestamp(dt) -> str:
    """Format a datetime as explicit ISO-8601 UTC string ending in 'Z'."""
    from datetime import timezone

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.isoformat().replace("+00:00", "Z")


def _coerce_utc_now(now=None):
    from datetime import datetime, timezone

    if now is None:
        return datetime.now(timezone.utc)
    if isinstance(now, str):
        parsed = parse_utc_timestamp(now)
        return parsed if parsed is not None else datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def clamp_dream_breaker_cooldown_minutes(raw) -> int:
    """Validate and clamp dream_breaker_cooldown_minutes into [1, 1440], default 60."""
    try:
        val = int(str(raw).strip())
    except (TypeError, ValueError):
        return DREAM_BREAKER_DEFAULT_COOLDOWN_MINUTES
    if val < DREAM_BREAKER_MIN_COOLDOWN_MINUTES:
        return DREAM_BREAKER_MIN_COOLDOWN_MINUTES
    if val > DREAM_BREAKER_MAX_COOLDOWN_MINUTES:
        return DREAM_BREAKER_MAX_COOLDOWN_MINUTES
    return val


async def _read_dream_breaker_cooldown(db, cooldown_minutes: Optional[int] = None) -> int:
    if cooldown_minutes is not None:
        return clamp_dream_breaker_cooldown_minutes(cooldown_minutes)
    async with db.execute(
        "SELECT value FROM meta WHERE key = 'dream_breaker_cooldown_minutes'"
    ) as cur:
        row = await cur.fetchone()
    return clamp_dream_breaker_cooldown_minutes(row[0] if row else None)


async def _ensure_dream_breaker_row(db, user_id: str, now_dt) -> dict:
    """Return existing dream_breaker_state row or bootstrap once from dream_logs history."""
    async with db.execute(
        """SELECT user_id, consecutive_failures, opened_at, probe_until, generation, updated_at
           FROM dream_breaker_state WHERE user_id = ?""",
        (user_id,),
    ) as cur:
        row = await cur.fetchone()
    if row is not None:
        return dict(row)

    # First access only: bootstrap from historical failures after the latest operational success.
    async with db.execute(
        """SELECT status, created_at
           FROM dream_logs
           WHERE user_id = ?
           ORDER BY created_at DESC, rowid DESC""",
        (user_id,),
    ) as cur:
        log_rows = await cur.fetchall()

    failures = 0
    latest_failure_at = None
    for lr in log_rows:
        st = lr["status"]
        if st == "success":
            break
        if st == "failed":
            failures += 1
            if latest_failure_at is None:
                latest_failure_at = lr["created_at"]

    opened_at = None
    if failures >= DREAM_BREAKER_THRESHOLD:
        fail_dt = parse_utc_timestamp(latest_failure_at) or now_dt
        opened_at = format_utc_timestamp(fail_dt)

    now_str = format_utc_timestamp(now_dt)
    await db.execute(
        """INSERT OR IGNORE INTO dream_breaker_state
           (user_id, consecutive_failures, opened_at, probe_until, generation, updated_at)
           VALUES (?, ?, ?, NULL, 0, ?)""",
        (user_id, failures, opened_at, now_str),
    )
    async with db.execute(
        """SELECT user_id, consecutive_failures, opened_at, probe_until, generation, updated_at
           FROM dream_breaker_state WHERE user_id = ?""",
        (user_id,),
    ) as cur:
        created = await cur.fetchone()
    return dict(created)


def _compute_breaker_view(row: dict, now_dt, cooldown_minutes: int) -> dict:
    from datetime import timedelta

    failures = int(row.get("consecutive_failures") or 0)
    opened_at_raw = row.get("opened_at")
    probe_until_raw = row.get("probe_until")
    generation = int(row.get("generation") or 0)

    if not opened_at_raw:
        return {
            "state": "closed",
            "consecutive_failures": failures,
            "retry_at": None,
            "generation": generation,
            "opened_at": None,
            "probe_until": None,
        }

    opened_dt = parse_utc_timestamp(opened_at_raw) or now_dt
    retry_dt = opened_dt + timedelta(minutes=cooldown_minutes)
    probe_dt = parse_utc_timestamp(probe_until_raw) if probe_until_raw else None

    if now_dt < retry_dt:
        return {
            "state": "open",
            "consecutive_failures": failures,
            "retry_at": format_utc_timestamp(retry_dt),
            "generation": generation,
            "opened_at": format_utc_timestamp(opened_dt),
            "probe_until": format_utc_timestamp(probe_dt) if probe_dt and probe_dt > now_dt else None,
        }

    # Cooldown has elapsed -> half_open
    active_probe_until = format_utc_timestamp(probe_dt) if (probe_dt and probe_dt > now_dt) else None
    return {
        "state": "half_open",
        "consecutive_failures": failures,
        "retry_at": active_probe_until,
        "generation": generation,
        "opened_at": format_utc_timestamp(opened_dt),
        "probe_until": active_probe_until,
    }


async def get_dream_breaker_status(
    user_id: str,
    now=None,
    *,
    cooldown_minutes: Optional[int] = None,
) -> dict:
    """Returns current Dream circuit breaker status for user_id, bootstrapping on first access."""
    now_dt = _coerce_utc_now(now)
    async with aiosqlite.connect(DB_PATH, timeout=10.0) as db:
        db.row_factory = aiosqlite.Row
        cd = await _read_dream_breaker_cooldown(db, cooldown_minutes)
        async with db.execute(
            """SELECT user_id, consecutive_failures, opened_at, probe_until, generation, updated_at
               FROM dream_breaker_state WHERE user_id = ?""",
            (user_id,),
        ) as cur:
            existing = await cur.fetchone()
        if existing is not None:
            row = dict(existing)
        else:
            await db.execute("BEGIN IMMEDIATE")
            try:
                row = await _ensure_dream_breaker_row(db, user_id, now_dt)
                await db.commit()
            except Exception:
                await db.rollback()
                raise
        return _compute_breaker_view(row, now_dt, cd)


async def try_acquire_dream_probe(
    user_id: str,
    now=None,
    *,
    cooldown_minutes: Optional[int] = None,
    lease_seconds: int = DREAM_BREAKER_PROBE_LEASE_SECONDS,
    allow_open: bool = False,
) -> dict:
    """Atomically check breaker state and reserve a single probe lease when half_open."""
    from datetime import timedelta

    now_dt = _coerce_utc_now(now)
    now_str = format_utc_timestamp(now_dt)
    async with aiosqlite.connect(DB_PATH, timeout=10.0) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        try:
            cd = await _read_dream_breaker_cooldown(db, cooldown_minutes)
            row = await _ensure_dream_breaker_row(db, user_id, now_dt)
            gen = int(row["generation"] or 0)
            opened_at_raw = row["opened_at"]

            if not opened_at_raw:
                await db.commit()
                return {
                    "allowed": True,
                    "mode": "closed",
                    "state": "closed",
                    "consecutive_failures": int(row["consecutive_failures"] or 0),
                    "retry_at": None,
                    "generation": gen,
                }

            opened_dt = parse_utc_timestamp(opened_at_raw) or now_dt
            retry_dt = opened_dt + timedelta(minutes=cd)
            if now_dt < retry_dt:
                await db.commit()
                return {
                    "allowed": allow_open,
                    "mode": "open",
                    "state": "open",
                    "consecutive_failures": int(row["consecutive_failures"] or 0),
                    "retry_at": format_utc_timestamp(retry_dt),
                    "generation": gen,
                }

            probe_dt = parse_utc_timestamp(row["probe_until"]) if row["probe_until"] else None
            if probe_dt is not None and probe_dt > now_dt:
                await db.commit()
                return {
                    "allowed": False,
                    "mode": "probe_busy",
                    "state": "half_open",
                    "consecutive_failures": int(row["consecutive_failures"] or 0),
                    "retry_at": format_utc_timestamp(probe_dt),
                    "generation": gen,
                }

            lease_until = format_utc_timestamp(now_dt + timedelta(seconds=max(1, int(lease_seconds))))
            cur = await db.execute(
                """UPDATE dream_breaker_state
                   SET probe_until = ?, updated_at = ?, generation = generation + 1
                   WHERE user_id = ? AND generation = ?""",
                (lease_until, now_str, user_id, gen),
            )
            await db.commit()
            if cur.rowcount != 1:
                return {
                    "allowed": False,
                    "mode": "conflict",
                    "state": "half_open",
                    "consecutive_failures": int(row["consecutive_failures"] or 0),
                    "retry_at": lease_until,
                    "generation": gen,
                }
            return {
                "allowed": True,
                "mode": "probe",
                "state": "half_open",
                "consecutive_failures": int(row["consecutive_failures"] or 0),
                "retry_at": lease_until,
                "probe_until": lease_until,
                "generation": gen + 1,
            }
        except Exception:
            await db.rollback()
            raise


async def record_dream_attempt(
    user_id: str,
    generation: Optional[int],
    outcome: str,
    now=None,
    *,
    cooldown_minutes: Optional[int] = None,
) -> dict:
    """Record the outcome of a real Dream consolidation attempt for circuit breaker tracking."""
    now_dt = _coerce_utc_now(now)
    now_str = format_utc_timestamp(now_dt)
    norm_outcome = (outcome or "").strip().lower()
    if norm_outcome in ("failed", "failure", "error"):
        norm_outcome = "failure"
    elif norm_outcome in ("no_op", "aborted_safety", "cancelled", "canceled", "neutral"):
        norm_outcome = "neutral"
    elif norm_outcome == "success":
        norm_outcome = "success"
    else:
        norm_outcome = "neutral"

    async with aiosqlite.connect(DB_PATH, timeout=10.0) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        try:
            cd = await _read_dream_breaker_cooldown(db, cooldown_minutes)
            row = await _ensure_dream_breaker_row(db, user_id, now_dt)
            cur_gen = int(row["generation"] or 0)

            if generation is not None and cur_gen != int(generation):
                await db.commit()
                view = _compute_breaker_view(row, now_dt, cd)
                view["ignored_stale_generation"] = True
                view["transitioned_to_open"] = False
                return view

            failures = int(row["consecutive_failures"] or 0)
            opened_at = row["opened_at"]
            transitioned_to_open = False

            if norm_outcome == "success":
                failures = 0
                opened_at = None
            elif norm_outcome == "failure":
                failures += 1
                # A manual run during OPEN can succeed, but a failure must not
                # restart the cooldown or emit another warning. A failed probe can.
                if row["probe_until"] is not None or (
                    opened_at is None and failures >= DREAM_BREAKER_THRESHOLD
                ):
                    opened_at = now_str
                    transitioned_to_open = True
            else:
                # neutral (no_op, aborted_safety, cancelled): keep failure streak & opened_at, just release probe
                pass

            await db.execute(
                """UPDATE dream_breaker_state
                   SET consecutive_failures = ?, opened_at = ?, probe_until = NULL, updated_at = ?
                   WHERE user_id = ? AND generation = ?""",
                (failures, opened_at, now_str, user_id, cur_gen),
            )
            await db.commit()
            updated_row = {
                "user_id": user_id,
                "consecutive_failures": failures,
                "opened_at": opened_at,
                "probe_until": None,
                "generation": cur_gen,
                "updated_at": now_str,
            }
            view = _compute_breaker_view(updated_row, now_dt, cd)
            view["ignored_stale_generation"] = False
            view["transitioned_to_open"] = transitioned_to_open
            return view
        except Exception:
            await db.rollback()
            raise


async def reset_dream_breaker(user_id: str, now=None) -> dict:
    """Idempotently reset user's Dream circuit breaker, incrementing generation and preserving history/snapshots."""
    now_dt = _coerce_utc_now(now)
    now_str = format_utc_timestamp(now_dt)
    async with aiosqlite.connect(DB_PATH, timeout=10.0) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        try:
            async with db.execute(
                "SELECT generation FROM dream_breaker_state WHERE user_id = ?",
                (user_id,),
            ) as cur:
                row = await cur.fetchone()
            if row is not None:
                new_gen = int(row["generation"] or 0) + 1
                await db.execute(
                    """UPDATE dream_breaker_state
                       SET consecutive_failures = 0, opened_at = NULL, probe_until = NULL,
                           generation = ?, updated_at = ?
                       WHERE user_id = ?""",
                    (new_gen, now_str, user_id),
                )
            else:
                new_gen = 1
                await db.execute(
                    """INSERT INTO dream_breaker_state
                       (user_id, consecutive_failures, opened_at, probe_until, generation, updated_at)
                       VALUES (?, 0, NULL, NULL, ?, ?)""",
                    (user_id, new_gen, now_str),
                )
            await db.commit()
        except Exception:
            await db.rollback()
            raise
    return {
        "state": "closed",
        "consecutive_failures": 0,
        "retry_at": None,
        "generation": new_gen,
    }


async def clear_orphan_dream_probes(now=None) -> int:
    """Expire leases that cannot still be owned by a healthy worker."""
    now_str = format_utc_timestamp(_coerce_utc_now(now))
    async with aiosqlite.connect(DB_PATH, timeout=10.0) as db:
        cur = await db.execute(
            """UPDATE dream_breaker_state
               SET probe_until = NULL, updated_at = ?, generation = generation + 1
               WHERE probe_until IS NOT NULL
                 AND julianday(probe_until) <= julianday(?)""",
            (now_str, now_str),
        )
        await db.commit()
        return cur.rowcount or 0


async def get_last_dream_success_at(user_id: str) -> Optional[str]:
    """Return created_at of the most recent successful dream consolidation for user_id."""
    async with aiosqlite.connect(DB_PATH, timeout=10.0) as db:
        async with db.execute(
            """SELECT created_at FROM dream_logs
               WHERE user_id = ? AND status = 'success'
               ORDER BY created_at DESC, rowid DESC
               LIMIT 1""",
            (user_id,),
        ) as cur:
            row = await cur.fetchone()
        return row[0] if row and row[0] else None


async def count_active_memory_facts(user_id: str) -> int:
    """Fast COUNT(*) of active memory facts for eligibility checks."""
    async with aiosqlite.connect(DB_PATH, timeout=10.0) as db:
        async with db.execute(
            """SELECT COUNT(*) FROM user_memory
               WHERE user_id = ?
                 AND is_active = 1
                 AND COALESCE(NULLIF(status, ''), 'active') = 'active'""",
            (user_id,),
        ) as cur:
            row = await cur.fetchone()
        return int(row[0] or 0) if row else 0


async def increment_memory_extraction_stats(user_id: str) -> None:
    """Bump extraction counters after a successful background extract."""
    from datetime import datetime, timezone
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    total_key = f"memory_extractions_total_{user_id}"
    day_key = f"memory_extractions_day_{user_id}"
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT value FROM meta WHERE key = ?", (total_key,)) as cur:
            row = await cur.fetchone()
        total = int(row[0]) + 1 if row and str(row[0]).isdigit() else 1
        await db.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (total_key, str(total)),
        )
        async with db.execute("SELECT value FROM meta WHERE key = ?", (day_key,)) as cur:
            row = await cur.fetchone()
        day_count = 1
        if row and row[0] and "|" in row[0]:
            d, c = row[0].split("|", 1)
            if d == today:
                try:
                    day_count = int(c) + 1
                except ValueError:
                    day_count = 1
        await db.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (day_key, f"{today}|{day_count}"),
        )
        await db.commit()


async def get_user_profile(user_id: str) -> dict:
    """Returns server-side profile or empty defaults."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        try:
            async with db.execute(
                """SELECT user_id, display_name, full_name, occupation,
                          custom_instructions, memory_enabled,
                          COALESCE(memory_epoch, 0) AS memory_epoch, updated_at
                   FROM user_profiles WHERE user_id = ?""",
                (user_id,),
            ) as cur:
                row = await cur.fetchone()
        except (sqlite3.OperationalError, aiosqlite.OperationalError):
            async with db.execute(
                """SELECT user_id, display_name, full_name, occupation,
                          custom_instructions, memory_enabled, updated_at
                   FROM user_profiles WHERE user_id = ?""",
                (user_id,),
            ) as cur:
                row = await cur.fetchone()
        if not row:
            return {
                "user_id": user_id,
                "display_name": "",
                "full_name": "",
                "occupation": "",
                "custom_instructions": "",
                "memory_enabled": 1,
                "memory_epoch": 0,
                "updated_at": None,
            }
        data = dict(row)
        data.setdefault("memory_epoch", 0)
        return data


async def get_memory_summary(user_id: str, scope: str = "global", scope_ref: str = "") -> dict | None:
    """Returns one summary row or None."""
    scope_ref = scope_ref or ""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT id, user_id, scope, scope_ref, summary_md, updated_at
               FROM user_memory_summaries
               WHERE user_id = ? AND scope = ? AND scope_ref = ?""",
            (user_id, scope, scope_ref),
        ) as cur:
            row = await cur.fetchone()
        return dict(row) if row else None


async def get_memory_context_metadata(
    user_id: str,
    conversation_id: str,
    *,
    project_id: str | None = None,
) -> tuple[dict | None, str | None, dict | None]:
    """Load global/project summaries using canonical project_id (never leaking across projects)."""
    async with aiosqlite.connect(DB_PATH, timeout=10.0) as db:
        db.row_factory = aiosqlite.Row

        async with db.execute(
            """SELECT id, user_id, scope, scope_ref, summary_md, updated_at
               FROM user_memory_summaries
               WHERE user_id = ? AND scope = 'global' AND scope_ref = ''""",
            (user_id,),
        ) as cur:
            row = await cur.fetchone()
        global_summary = dict(row) if row else None

        canonical_pid = project_id
        project_tag = None
        if not canonical_pid and conversation_id:
            try:
                async with db.execute(
                    """SELECT c.project_id, c.project_tag, p.archived
                       FROM conversations c
                       LEFT JOIN projects p ON p.id = c.project_id AND p.user_id = c.user_id
                       WHERE c.id = ? AND c.user_id = ?""",
                    (conversation_id, user_id),
                ) as cur:
                    crow = await cur.fetchone()
                if crow:
                    if crow["project_id"] and not crow["archived"]:
                        canonical_pid = crow["project_id"]
                    elif not crow["project_id"] and crow["project_tag"] and str(crow["project_tag"]).strip():
                        project_tag = str(crow["project_tag"]).strip()
            except Exception:
                async with db.execute(
                    "SELECT project_tag FROM conversations WHERE id = ? AND user_id = ?",
                    (conversation_id, user_id),
                ) as cur:
                    crow = await cur.fetchone()
                if crow and crow[0] and str(crow[0]).strip():
                    project_tag = str(crow[0]).strip()

        project_summary = None
        summary_ref = canonical_pid or (project_tag.lower() if project_tag else None)
        if summary_ref:
            async with db.execute(
                """SELECT id, user_id, scope, scope_ref, summary_md, updated_at
                   FROM user_memory_summaries
                   WHERE user_id = ? AND scope = 'project' AND scope_ref = ?""",
                (user_id, summary_ref),
            ) as cur:
                row = await cur.fetchone()
            project_summary = dict(row) if row else None

    return global_summary, summary_ref, project_summary


async def list_memory_summaries(user_id: str, scope: str | None = None) -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        if scope:
            async with db.execute(
                """SELECT id, user_id, scope, scope_ref, summary_md, updated_at
                   FROM user_memory_summaries
                   WHERE user_id = ? AND scope = ?
                   ORDER BY updated_at DESC""",
                (user_id, scope),
            ) as cur:
                return [dict(r) for r in await cur.fetchall()]
        async with db.execute(
            """SELECT id, user_id, scope, scope_ref, summary_md, updated_at
               FROM user_memory_summaries
               WHERE user_id = ?
               ORDER BY scope, updated_at DESC""",
            (user_id,),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def upsert_memory_summary(
    user_id: str,
    scope: str,
    summary_md: str,
    scope_ref: str = "",
) -> dict:
    """Insert or replace a rolling summary for user/scope."""
    import uuid

    scope_ref = scope_ref or ""
    summary_md = (summary_md or "").strip()
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            """SELECT id FROM user_memory_summaries
               WHERE user_id = ? AND scope = ? AND scope_ref = ?""",
            (user_id, scope, scope_ref),
        ) as cur:
            existing = await cur.fetchone()
        if existing:
            await db.execute(
                """UPDATE user_memory_summaries
                   SET summary_md = ?, updated_at = datetime('now')
                   WHERE id = ?""",
                (summary_md, existing[0]),
            )
            await db.commit()
            sid = existing[0]
        else:
            sid = str(uuid.uuid4())
            await db.execute(
                """INSERT INTO user_memory_summaries
                   (id, user_id, scope, scope_ref, summary_md, updated_at)
                   VALUES (?, ?, ?, ?, ?, datetime('now'))""",
                (sid, user_id, scope, scope_ref, summary_md),
            )
            await db.commit()
    return await get_memory_summary(user_id, scope, scope_ref) or {
        "id": sid,
        "user_id": user_id,
        "scope": scope,
        "scope_ref": scope_ref,
        "summary_md": summary_md,
    }


async def delete_memory_summary(user_id: str, scope: str, scope_ref: str = "") -> None:
    scope_ref = scope_ref or ""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """DELETE FROM user_memory_summaries
               WHERE user_id = ? AND scope = ? AND scope_ref = ?""",
            (user_id, scope, scope_ref),
        )
        await db.commit()


async def delete_orphaned_memory_summaries(user_id: str, keep_project_refs: set[str] | None = None) -> int:
    """
    Remove project summaries whose scope_ref is not in keep_project_refs.
    If keep_project_refs is empty/None, deletes all project-scoped summaries.
    Global summary is left alone (caller handles empty global).
    """
    keep = { (r or "").strip().lower() for r in (keep_project_refs or set()) if (r or "").strip() }
    async with aiosqlite.connect(DB_PATH) as db:
        if not keep:
            cur = await db.execute(
                "DELETE FROM user_memory_summaries WHERE user_id = ? AND scope = 'project'",
                (user_id,),
            )
        else:
            # Delete project summaries not in keep list
            async with db.execute(
                "SELECT id, scope_ref FROM user_memory_summaries WHERE user_id = ? AND scope = 'project'",
                (user_id,),
            ) as cur:
                rows = await cur.fetchall()
            to_delete = [r[0] for r in rows if (r[1] or "").strip().lower() not in keep]
            if not to_delete:
                return 0
            placeholders = ",".join("?" * len(to_delete))
            cur = await db.execute(
                f"DELETE FROM user_memory_summaries WHERE id IN ({placeholders})",
                to_delete,
            )
        await db.commit()
        return cur.rowcount if cur.rowcount is not None else 0


async def get_conversation_project_tag(conversation_id: str, user_id: str | None = None) -> str | None:
    async with aiosqlite.connect(DB_PATH) as db:
        if user_id is not None:
            sql = "SELECT project_tag FROM conversations WHERE id = ? AND user_id = ?"
            params = (conversation_id, user_id)
        else:
            sql = "SELECT project_tag FROM conversations WHERE id = ?"
            params = (conversation_id,)
        async with db.execute(sql, params) as cur:
            row = await cur.fetchone()
        if not row:
            return None
        tag = row[0]
        return tag.strip() if tag and str(tag).strip() else None


async def set_conversation_project_tag(conversation_id: str, project_tag: str | None) -> None:
    tag = (project_tag or "").strip() or None
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE conversations SET project_tag = ?, updated_at = datetime('now') WHERE id = ?",
            (tag, conversation_id),
        )
        await db.commit()


async def mark_conversation_memory_extracted(
    conversation_id: str,
    *,
    up_to_rowid: int | None = None,
    extracted_at: str | None = None,
) -> None:
    """Atualiza cursor de extração da conversa de forma monotônica pela origem processada."""
    async with aiosqlite.connect(DB_PATH) as db:
        stamp = extracted_at
        if up_to_rowid is not None:
            try:
                await db.execute(
                    """UPDATE conversations
                       SET memory_extracted_up_to_rowid = MAX(COALESCE(memory_extracted_up_to_rowid, 0), ?),
                           memory_extracted_at = CASE
                               WHEN ? IS NOT NULL AND (memory_extracted_at IS NULL OR datetime(?) >= datetime(memory_extracted_at))
                                   THEN ?
                               WHEN memory_extracted_at IS NULL
                                   THEN datetime('now')
                               WHEN ? >= COALESCE(memory_extracted_up_to_rowid, 0)
                                   THEN datetime('now')
                               ELSE memory_extracted_at
                           END
                       WHERE id = ?""",
                    (int(up_to_rowid), stamp, stamp, stamp, int(up_to_rowid), conversation_id),
                )
                await db.commit()
                return
            except (sqlite3.OperationalError, aiosqlite.OperationalError):
                pass
        if stamp is not None:
            await db.execute(
                """UPDATE conversations
                   SET memory_extracted_at = CASE
                       WHEN memory_extracted_at IS NULL OR datetime(?) >= datetime(memory_extracted_at)
                           THEN ?
                       ELSE memory_extracted_at
                   END
                   WHERE id = ?""",
                (stamp, stamp, conversation_id),
            )
        else:
            await db.execute(
                "UPDATE conversations SET memory_extracted_at = datetime('now') WHERE id = ?",
                (conversation_id,),
            )
        await db.commit()


# M4: idle extraction defaults (minutes / days / batch size)
MEMORY_IDLE_MINUTES = 120          # conversation quiet for 2h
MEMORY_IDLE_MAX_AGE_DAYS = 7       # ignore chats older than a week
MEMORY_IDLE_BATCH = 8              # max conversations per job tick
MEMORY_IDLE_MIN_MESSAGES = 2       # need at least user+assistant


async def list_idle_conversations_for_memory(
    idle_minutes: int = MEMORY_IDLE_MINUTES,
    max_age_days: int = MEMORY_IDLE_MAX_AGE_DAYS,
    limit: int = MEMORY_IDLE_BATCH,
    min_messages: int = MEMORY_IDLE_MIN_MESSAGES,
) -> list[dict]:
    """
    Conversations that:
      - belong to a user with memory_enabled != 0
      - have enough messages
      - have been idle for `idle_minutes` (no new activity)
      - are not older than `max_age_days`
      - have never been extracted OR have new activity since last extraction
      - do not already have a pending/running background memory_extract job
    """
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        try:
            async with db.execute(
                """
                SELECT c.id AS conversation_id,
                       c.user_id AS user_id,
                       c.model_id AS model_id,
                       c.provider_id AS provider_id,
                       c.updated_at AS updated_at,
                       c.memory_extracted_at AS memory_extracted_at,
                       COUNT(m.id) AS message_count,
                       MAX(m.rowid) AS max_message_rowid
                FROM conversations c
                INNER JOIN messages m ON m.conversation_id = c.id
                LEFT JOIN user_profiles up ON up.user_id = c.user_id
                WHERE c.user_id IS NOT NULL
                  AND COALESCE(up.memory_enabled, 1) = 1
                  AND COALESCE(m.kind, 'normal') <> 'proactive'
                  AND datetime(c.updated_at) <= datetime('now', ?)
                  AND datetime(c.updated_at) >= datetime('now', ?)
                  AND NOT EXISTS (
                      SELECT 1 FROM background_jobs bj
                      WHERE bj.conversation_id = c.id
                        AND bj.job_type = 'memory_extract'
                        AND bj.status IN ('pending', 'running')
                        AND bj.invalidated_at IS NULL
                  )
                GROUP BY c.id
                HAVING COUNT(m.id) >= ?
                   AND (
                        c.memory_extracted_at IS NULL
                     OR datetime(c.memory_extracted_at) < datetime(c.updated_at)
                     OR MAX(m.rowid) > COALESCE(c.memory_extracted_up_to_rowid, 0)
                   )
                ORDER BY c.updated_at DESC
                LIMIT ?
                """,
                (
                    f"-{int(idle_minutes)} minutes",
                    f"-{int(max_age_days)} days",
                    int(min_messages),
                    int(limit),
                ),
            ) as cur:
                rows = await cur.fetchall()
                return [dict(r) for r in rows]
        except (sqlite3.OperationalError, aiosqlite.OperationalError):
            async with db.execute(
                """
                SELECT c.id AS conversation_id,
                       c.user_id AS user_id,
                       c.model_id AS model_id,
                       c.provider_id AS provider_id,
                       c.updated_at AS updated_at,
                       c.memory_extracted_at AS memory_extracted_at,
                       COUNT(m.id) AS message_count
                FROM conversations c
                INNER JOIN messages m ON m.conversation_id = c.id
                LEFT JOIN user_profiles up ON up.user_id = c.user_id
                WHERE c.user_id IS NOT NULL
                  AND COALESCE(up.memory_enabled, 1) = 1
                  AND datetime(c.updated_at) <= datetime('now', ?)
                  AND datetime(c.updated_at) >= datetime('now', ?)
                  AND (
                        c.memory_extracted_at IS NULL
                     OR datetime(c.memory_extracted_at) < datetime(c.updated_at)
                  )
                GROUP BY c.id
                HAVING COUNT(m.id) >= ?
                ORDER BY c.updated_at DESC
                LIMIT ?
                """,
                (
                    f"-{int(idle_minutes)} minutes",
                    f"-{int(max_age_days)} days",
                    int(min_messages),
                    int(limit),
                ),
            ) as cur:
                rows = await cur.fetchall()
                return [dict(r) for r in rows]


async def upsert_user_profile(
    user_id: str,
    display_name: str | None = None,
    full_name: str | None = None,
    occupation: str | None = None,
    custom_instructions: str | None = None,
    memory_enabled: int | None = None,
) -> dict:
    """Creates or updates user profile fields (only provided keys are changed)."""
    current = await get_user_profile(user_id)
    new_display = display_name if display_name is not None else current.get("display_name") or ""
    new_full = full_name if full_name is not None else current.get("full_name") or ""
    new_occ = occupation if occupation is not None else current.get("occupation") or ""
    new_instr = custom_instructions if custom_instructions is not None else current.get("custom_instructions") or ""
    new_mem = memory_enabled if memory_enabled is not None else int(current.get("memory_enabled", 1) or 1)

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """INSERT INTO user_profiles
               (user_id, display_name, full_name, occupation, custom_instructions, memory_enabled, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, datetime('now'))
               ON CONFLICT(user_id) DO UPDATE SET
                 display_name = excluded.display_name,
                 full_name = excluded.full_name,
                 occupation = excluded.occupation,
                 custom_instructions = excluded.custom_instructions,
                 memory_enabled = excluded.memory_enabled,
                 updated_at = datetime('now')""",
            (user_id, new_display, new_full, new_occ, new_instr, int(new_mem)),
        )
        if memory_enabled is not None and int(memory_enabled) == 0:
            try:
                await db.execute(
                    "UPDATE user_profiles SET memory_epoch = COALESCE(memory_epoch, 0) + 1 WHERE user_id = ?",
                    (user_id,),
                )
            except (sqlite3.OperationalError, aiosqlite.OperationalError):
                pass
            try:
                await db.execute(
                    """UPDATE background_jobs
                       SET status = 'cancelled',
                           invalidated_at = datetime('now'),
                           last_error_code = 'memory_disabled',
                           updated_at = datetime('now')
                       WHERE user_id = ? AND job_type = 'memory_extract' AND status IN ('pending', 'running')""",
                    (user_id,),
                )
            except (sqlite3.OperationalError, aiosqlite.OperationalError):
                pass
        await db.commit()
    return await get_user_profile(user_id)


def extract_suggested_model(error_msg: str) -> Optional[str]:
    """Extrai via regex eventual modelo substituto sugerido pela API no corpo do erro."""
    if not error_msg:
        return None
    patterns = [
        r"(?:update(?:\s+your\s+code)?\s+to\s+use|switch\s+to|migrated?\s+to|replaced\s+by|recommend(?:ed)?\s+using)\s+[`'\"]?([a-zA-Z0-9_\.\-\/]+)[`'\"]?",
        r"(?:use|try)\s+[`'\"]?([a-zA-Z0-9_\.\-\/]+)[`'\"]?\s+instead",
    ]
    for pattern in patterns:
        m = re.search(pattern, error_msg, re.IGNORECASE)
        if m:
            candidate = m.group(1).rstrip(".,;'\"`)]")
            if candidate and candidate.lower() not in ("the", "a", "an", "another", "our", "new"):
                return candidate
    return None


def classify_model_error(error_msg: str) -> dict:
    """
    Classifica erros de chamada a modelos para distinguir desativação permanente,
    depreciação de modelos (404/deprecated), modelos inexistentes e erros de billing/quota.
    """
    if not error_msg:
        return {
            "is_deactivation": False,
            "reason": "none",
            "suggested_model": None,
            "status_message": "unknown",
        }

    error_lower = error_msg.lower()
    suggested_model = extract_suggested_model(error_msg)

    # 1. Modelo aposentado / descontinuado (HTTP 404 / deprecated)
    deprecated_triggers = [
        "no longer available",
        "deprecated",
        "is sunset",
        "has been sunset",
        "has been shut down",
        "no longer supported",
        "discontinued",
    ]
    if any(trigger in error_lower for trigger in deprecated_triggers):
        status_msg = "model_deprecated"
        if suggested_model:
            status_msg = f"model_deprecated: suggested replacement '{suggested_model}'"
        return {
            "is_deactivation": True,
            "reason": "model_deprecated",
            "suggested_model": suggested_model,
            "status_message": status_msg,
        }

    # 2. Modelo inexistente / não encontrado (HTTP 404 / not found)
    not_found_triggers = [
        "model not found",
        "not_found",
        "not found",
        "model_not_found",
        "invalid_model",
        "invalid model",
        "404 page not found",
        "function '",
        "does not include the requested model",
    ]
    if any(trigger in error_lower for trigger in not_found_triggers):
        status_msg = "model_not_found"
        if suggested_model:
            status_msg = f"model_not_found: suggested replacement '{suggested_model}'"
        return {
            "is_deactivation": True,
            "reason": "model_not_found",
            "suggested_model": suggested_model,
            "status_message": status_msg,
        }

    # 3. Cota esgotada / limites de uso temporários (HTTP 402, usage limit, etc.)
    # Não deve desativar permanentemente (enabled=0), apenas aplicar cooldown
    from backend.ranking.quota import is_quota_exhausted_error
    if is_quota_exhausted_error(error_msg):
        return {
            "is_deactivation": False,
            "reason": "quota_exhausted",
            "suggested_model": suggested_model,
            "status_message": "quota_exhausted",
        }

    # 4. Erros reais de faturamento / assinatura / plano
    billing_triggers = [
        "requires a subscription",
        "upgrade for access",
        "ollama.com/upgrade",
        "billing_limit_reached",
        "credit balance is too low",
        "insufficient_quota",
        "insufficient quota",
        "credit limit",
        "billing limit",
        "payment required",
        "plan does not include",
        "insufficient credits",
        "insufficient balance",
    ]
    if any(trigger in error_lower for trigger in billing_triggers):
        return {
            "is_deactivation": True,
            "reason": "billing_error",
            "suggested_model": suggested_model,
            "status_message": "billing_subscription_error",
        }

    return {
        "is_deactivation": False,
        "reason": "none",
        "suggested_model": suggested_model,
        "status_message": "none",
    }


async def check_and_deactivate_model(
    model_id: str, error_msg: str, db=None, *, diagnostic_safe: bool = False,
) -> bool:
    """
    Verifica se o erro indica um modelo aposentado (deprecated), não encontrado (not found)
    ou erro financeiro/plano/assinatura (billing), desativando-o automaticamente no banco
    com a classificação e sugestão corretas.
    Se for limite de cota temporário (quota_exhausted), registra em model_quota_status sem desativar.
    Retorna True se o modelo foi desativado, False caso contrário.
    """
    if not model_id:
        return False
        
    classification = classify_model_error(error_msg)
    diagnostic = classification["status_message"] if diagnostic_safe else error_msg
    if classification.get("reason") == "quota_exhausted":
        from backend.ranking.quota import mark_model_exhausted
        await mark_model_exhausted(model_id, db, retry_after=3600, error_msg=diagnostic)
        return False

    if not classification["is_deactivation"]:
        return False

    reason = classification["reason"]
    suggested = classification["suggested_model"]
    status_msg = classification["status_message"]

    try:
        should_close = False
        if db is None:
            db = await get_db()
            should_close = True

        await db.execute("UPDATE models SET enabled = 0, confirmed_free = 0 WHERE id = ?", (model_id,))
        
        # Registra no status de cota/erro para auditoria e visibilidade
        last_err = f"[{status_msg}]" if diagnostic_safe else f"[{status_msg}] {error_msg}"
        await db.execute(
            """
            INSERT INTO model_quota_status (model_id, status, consecutive_errors, last_error_message)
            VALUES (?, 'exhausted', 1, ?)
            ON CONFLICT(model_id) DO UPDATE SET
                status = 'exhausted',
                last_error_message = excluded.last_error_message
            """,
            (model_id, last_err)
        )
        await db.commit()

        try:
            from backend.ranking.smart_router import invalidate_model_cache
            invalidate_model_cache()
        except Exception:
            pass

        if reason == "model_deprecated":
            if suggested:
                logger.info(
                    "🚫 Model '%s' automatically disabled (model_deprecated). Suggested replacement: '%s'. Error: %s",
                    model_id, suggested, diagnostic
                )
            else:
                logger.info(
                    "🚫 Model '%s' automatically disabled (model_deprecated): %s",
                    model_id, diagnostic
                )
        elif reason == "model_not_found":
            if suggested:
                logger.warning(
                    "🚫 Model '%s' automatically disabled (model_not_found). Suggested replacement: '%s'. Error: %s",
                    model_id, suggested, diagnostic
                )
            else:
                logger.warning(
                    "🚫 Model '%s' automatically disabled (model_not_found): %s",
                    model_id, diagnostic
                )
        else:
            logger.error(
                "🚫 Model '%s' automatically disabled due to billing/subscription error: %s",
                model_id, diagnostic
            )

        if should_close:
            await db.close()
        return True
    except Exception as e:
        logger.error("Error auto-disabling model '%s':", model_id, exc_info=e)
        return False


async def get_router_policy(db=None) -> str:
    """Retorna a política configurada para o Smart Router ('economical_free' | 'balanced_smart' | 'max_performance')."""
    should_close = False
    if db is None:
        db = await get_db()
        should_close = True
    try:
        async with db.execute("SELECT value FROM meta WHERE key = 'router_policy'") as cur:
            row = await cur.fetchone()
            if row and row[0]:
                return row[0]
            return "balanced_smart"
    finally:
        if should_close:
            await db.close()


async def set_router_policy(policy: str, db=None) -> str:
    """Atualiza a política configurada para o Smart Router."""
    valid_policies = {"economical_free", "balanced_smart", "max_performance"}
    policy_norm = policy.lower().strip() if policy else "balanced_smart"
    if policy_norm not in valid_policies:
        policy_norm = "balanced_smart"
    should_close = False
    if db is None:
        db = await get_db()
        should_close = True
    try:
        await db.execute(
            "INSERT INTO meta (key, value) VALUES ('router_policy', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (policy_norm,)
        )
        await db.commit()
        return policy_norm
    finally:
        if should_close:
            await db.close()


async def upsert_chat_turn_state(
    db: aiosqlite.Connection,
    *,
    user_id: str,
    request_id: str,
    conversation_id: str | None = None,
    project_id: str | None = None,
    user_message_id: str | None = None,
    assistant_message_id: str | None = None,
    status: str = "accepted",
    partial_content: str | None = None,
    model_id: str | None = None,
    provider_id: str | None = None,
    error_message: str | None = None,
    tool_effects: Any = None,
    web_search_mode: str | None = None,
    memory_enabled: int | None = None,
    commit: bool = True,
) -> None:
    """Persiste estado durável do turno por (user_id, request_id) para reconciliação pós-reload.

    ``web_search_mode`` gravado vale para o pedido inteiro: o primeiro valor
    aceito é preservado (``COALESCE(existing, excluded)``) — um retry do
    mesmo request_id não o substitui; registros legados (NULL) são
    preenchidos pelo primeiro upsert que informar o modo.

    ``memory_enabled`` (1/0) segue a mesma regra: a escolha do primeiro aceite
    vence qualquer payload posterior do mesmo request_id. NULL em registros
    legados mantém o comportamento anterior (segue o payload).
    """
    if not user_id or not request_id:
        return
    import uuid
    import json as _json

    effects_json = _json.dumps(tool_effects, ensure_ascii=False) if tool_effects is not None else None
    row_id = str(uuid.uuid4())
    try:
        await db.execute(
            """INSERT INTO chat_turn_state (
                   id, user_id, request_id, conversation_id, project_id,
                   user_message_id, assistant_message_id, status,
                   partial_content, model_id, provider_id, error_message,
                   tool_effects_json, web_search_mode, memory_enabled, updated_at
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
               ON CONFLICT(user_id, request_id) DO UPDATE SET
                   conversation_id = COALESCE(excluded.conversation_id, chat_turn_state.conversation_id),
                   project_id = COALESCE(excluded.project_id, chat_turn_state.project_id),
                   user_message_id = COALESCE(excluded.user_message_id, chat_turn_state.user_message_id),
                   assistant_message_id = COALESCE(excluded.assistant_message_id, chat_turn_state.assistant_message_id),
                   status = excluded.status,
                   partial_content = COALESCE(excluded.partial_content, chat_turn_state.partial_content),
                   model_id = COALESCE(excluded.model_id, chat_turn_state.model_id),
                   provider_id = COALESCE(excluded.provider_id, chat_turn_state.provider_id),
                   error_message = COALESCE(excluded.error_message, chat_turn_state.error_message),
                   tool_effects_json = COALESCE(excluded.tool_effects_json, chat_turn_state.tool_effects_json),
                   web_search_mode = COALESCE(chat_turn_state.web_search_mode, excluded.web_search_mode),
                   memory_enabled = COALESCE(chat_turn_state.memory_enabled, excluded.memory_enabled),
                   updated_at = datetime('now')""",
            (
                row_id,
                user_id,
                request_id,
                conversation_id,
                project_id,
                user_message_id,
                assistant_message_id,
                status,
                partial_content,
                model_id,
                provider_id,
                error_message,
                effects_json,
                web_search_mode,
                memory_enabled,
            ),
        )
        if commit:
            await db.commit()
    except (sqlite3.OperationalError, aiosqlite.OperationalError):
        pass


async def save_chat_turn_partial(
    user_id: str | None,
    request_id: str | None,
    partial_content: str | None = None,
    *,
    status: str | None = None,
    error_message: str | None = None,
) -> None:
    """Atualiza partial_content (e opcionalmente status) de chat_turn_state em conexão curta isolada."""
    if not user_id or not request_id:
        return
    try:
        async with aiosqlite.connect(DB_PATH, timeout=5.0) as db:
            await db.execute(
                """UPDATE chat_turn_state
                   SET partial_content = COALESCE(?, partial_content),
                       status = CASE
                           WHEN status = 'completed' THEN status
                           WHEN ? IS NOT NULL THEN ?
                           ELSE status
                       END,
                       error_message = COALESCE(?, error_message),
                       updated_at = datetime('now')
                   WHERE user_id = ? AND request_id = ?""",
                (partial_content, status, status, error_message, user_id, request_id),
            )
            await db.commit()
    except Exception:
        pass


async def get_chat_turn_state(
    db: aiosqlite.Connection,
    user_id: str,
    request_id: str,
) -> dict | None:
    """Consulta estado reconciliável de um request_id pertencente ao user_id sem alterar row_factory da conexão."""
    if not user_id or not request_id:
        return None
    import json as _json

    try:
        async with db.execute(
            """SELECT id, user_id, request_id, conversation_id, project_id,
                      user_message_id, assistant_message_id, status,
                      partial_content, model_id, provider_id, error_message,
                      tool_effects_json, created_at, updated_at, web_search_mode,
                      memory_enabled
               FROM chat_turn_state
               WHERE user_id = ? AND request_id = ?""",
            (user_id, request_id),
        ) as cur:
            row = await cur.fetchone()
        if not row:
            return None
        raw_effects = row[12]
        effects_val = None
        if raw_effects:
            try:
                effects_val = _json.loads(raw_effects)
            except Exception:
                effects_val = None
        return {
            "id": row[0],
            "user_id": row[1],
            "request_id": row[2],
            "conversation_id": row[3],
            "project_id": row[4],
            "user_message_id": row[5],
            "assistant_message_id": row[6],
            "status": row[7],
            "partial_content": row[8],
            "model_id": row[9],
            "provider_id": row[10],
            "error_message": row[11],
            "tool_effects": effects_val,
            "created_at": row[13],
            "updated_at": row[14],
            "web_search_mode": row[15] if len(row) > 15 else None,
            "memory_enabled": row[16] if len(row) > 16 else None,
        }
    except (sqlite3.OperationalError, aiosqlite.OperationalError):
        return None


async def get_latest_incomplete_turn_for_conversation(
    db: aiosqlite.Connection,
    user_id: str,
    conversation_id: str,
) -> dict | None:
    """Retorna o último turno incompleto/interrompido/ativo desta conversa sem alterar row_factory."""
    if not user_id or not conversation_id:
        return None
    try:
        async with db.execute(
            """SELECT request_id, conversation_id, project_id, user_message_id,
                      assistant_message_id, status, partial_content, model_id,
                      provider_id, error_message, updated_at, web_search_mode,
                      memory_enabled
               FROM chat_turn_state
               WHERE user_id = ? AND conversation_id = ?
                 AND status IN ('accepted', 'streaming', 'stopped', 'incomplete', 'failed')
               ORDER BY updated_at DESC
               LIMIT 1""",
            (user_id, conversation_id),
        ) as cur:
            row = await cur.fetchone()
        if not row:
            return None
        memory_enabled_raw = row[12] if len(row) > 12 else None
        memory_enabled = None if memory_enabled_raw is None else bool(memory_enabled_raw)
        d: dict = {
            "request_id": row[0],
            "conversation_id": row[1],
            "project_id": row[2],
            "user_message_id": row[3],
            "assistant_message_id": row[4],
            "status": row[5],
            "partial_content": row[6],
            "model_id": row[7],
            "provider_id": row[8],
            "error_message": row[9],
            "updated_at": row[10],
            "web_search_mode": row[11] if len(row) > 11 else None,
            # Escolha do primeiro aceite (false preservado; null = legado).
            "use_memory": memory_enabled,
            "memory_enabled": memory_enabled,
        }
        # Garante que nenhuma resposta finalizada posterior invalidou este estado
        if d.get("assistant_message_id"):
            async with db.execute(
                "SELECT id FROM messages WHERE id = ? AND conversation_id = ? AND role = 'assistant'",
                (d["assistant_message_id"], conversation_id),
            ) as mcur:
                if await mcur.fetchone():
                    return None
        # Também recupera texto do usuário se disponível
        if d.get("user_message_id"):
            async with db.execute(
                "SELECT content FROM messages WHERE id = ? AND conversation_id = ?",
                (d["user_message_id"], conversation_id),
            ) as ucur:
                urow = await ucur.fetchone()
                if urow:
                    d["user_message"] = urow[0]
        return d
    except (sqlite3.OperationalError, aiosqlite.OperationalError):
        return None


async def recover_interrupted_chat_turns(db_path: str | Path | None = None) -> dict[str, int]:
    """Recupera estados de chat_turn_state deixados como accepted/streaming após restart."""
    import json as _json
    import uuid as _uuid

    resolved_db = str(db_path or DB_PATH)
    recovered_completed = 0
    marked_incomplete = 0
    try:
        async with aiosqlite.connect(resolved_db, timeout=10.0) as db:
            async with db.execute(
                """SELECT id, user_id, request_id, conversation_id, assistant_message_id
                   FROM chat_turn_state
                   WHERE status IN ('accepted', 'streaming')"""
            ) as cur:
                rows = await cur.fetchall()

            for row_id, uid, req_id, conv_id, asst_id in rows:
                found_msg_id = None
                found_content = None
                if conv_id:
                    candidate_id = asst_id
                    if not candidate_id and uid and req_id:
                        identity = _json.dumps([uid, req_id, "assistant"], separators=(",", ":"))
                        candidate_id = str(_uuid.uuid5(_uuid.NAMESPACE_URL, "nexuslocal:chat-request:" + identity))
                    if candidate_id:
                        async with db.execute(
                            """SELECT id, content FROM messages
                               WHERE id = ? AND conversation_id = ? AND role = 'assistant'""",
                            (candidate_id, conv_id),
                        ) as mcur:
                            mrow = await mcur.fetchone()
                        if mrow:
                            found_msg_id = mrow[0]
                            found_content = mrow[1]

                if found_msg_id:
                    await db.execute(
                        """UPDATE chat_turn_state
                           SET status = 'completed',
                               assistant_message_id = ?,
                               partial_content = COALESCE(?, partial_content),
                               updated_at = datetime('now')
                           WHERE id = ? AND status IN ('accepted', 'streaming')""",
                        (found_msg_id, found_content, row_id),
                    )
                    recovered_completed += 1
                else:
                    await db.execute(
                        """UPDATE chat_turn_state
                           SET status = 'incomplete',
                               error_message = COALESCE(NULLIF(error_message, ''), 'Servidor reiniciado durante a resposta.'),
                               updated_at = datetime('now')
                           WHERE id = ? AND status IN ('accepted', 'streaming')""",
                        (row_id,),
                    )
                    marked_incomplete += 1
            await db.commit()
    except (sqlite3.OperationalError, aiosqlite.OperationalError):
        pass
    return {"completed": recovered_completed, "incomplete": marked_incomplete}


