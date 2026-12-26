from typing import Optional
from fastapi import APIRouter, HTTPException, Depends
from pydantic import BaseModel
import httpx
import json
import os
import re
import uuid
from backend.database import get_db
from backend.logging_config import get_logger
from backend.models import ProviderUpdate, CustomProviderCreate, ModelToggle, ModelUpdate, FreeRegistryConfigUpdate
from backend.providers.custom import validate_custom_base_url, make_custom_provider_id

logger = get_logger(__name__)

from backend.providers.model_fetcher import ModelFetcher
from backend.auth import get_current_user, require_admin, hash_password, invalidate_user_state_cache
from backend.free_registry.sync import sync_free_registry

router = APIRouter(prefix="/api/admin", tags=["admin"])


def parse_reasoning_levels(raw):
    """Decode reasoning_levels stored as JSON text. Never raises — a bad row must not 500 the provider list."""
    if raw is None or raw == "":
        return None
    if not isinstance(raw, str):
        return raw
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return None


def derive_display_name(model_id: str) -> str:
    # Remove provider prefix if it exists in the model ID (e.g., "meta-llama/Llama-3...")
    parts = model_id.split("/")
    name = parts[-1]
    
    # Replace dashes/underscores with spaces
    name = name.replace("-", " ").replace("_", " ")
    
    # Title Case words
    words = name.split()
    # Keep acronyms uppercase, capitalize others
    formatted_words = []
    for w in words:
        if w.lower() in ["ai", "r1", "v3", "v4", "gpt", "nim", "qwen", "gemini", "llama", "coder"]:
            formatted_words.append(w.upper())
        else:
            formatted_words.append(w.capitalize())
            
    return " ".join(formatted_words)


async def _fetch_provider_meta(db, provider_id: str):
    async with db.execute(
        "SELECT id, owner_user_id, COALESCE(is_custom, 0), COALESCE(is_free, 0), base_url FROM providers WHERE id = ?",
        (provider_id,),
    ) as cur:
        return await cur.fetchone()


def _ensure_provider_accessible(row, user_id: str):
    """Raise 404 if provider does not exist or belongs to another user."""
    if not row:
        raise HTTPException(status_code=404, detail="Provedor não encontrado.")
    owner_user_id = row[1]
    if owner_user_id and owner_user_id != user_id:
        raise HTTPException(status_code=404, detail="Provedor não encontrado.")


async def sync_provider_models(provider_id: str, db, custom_api_key: str = None, recompute_scores: bool = True) -> dict:
    try:
        async with db.execute(
            "SELECT base_url, api_key, enabled, COALESCE(is_custom, 0), COALESCE(is_free, 0), owner_user_id FROM providers WHERE id = ?",
            (provider_id,),
        ) as cur:
            row = await cur.fetchone()
    except Exception:
        async with db.execute(
            "SELECT base_url, api_key, enabled, 0, COALESCE(is_free, 0), NULL FROM providers WHERE id = ?",
            (provider_id,),
        ) as cur:
            row = await cur.fetchone()
    if not row:
        return {"updated": 0, "skipped": 0, "errors": [f"Provider {provider_id} nao encontrado"]}
    base_url, global_api_key, enabled, is_custom, prov_is_free, owner_user_id = row
    is_custom_bool = bool(is_custom)
    if is_custom_bool:
        try:
            base_url = await validate_custom_base_url(base_url)
        except ValueError as exc:
            return {"updated": 0, "skipped": 0, "errors": [str(exc)]}
    
    from backend.providers.registry import resolve_env_api_key

    api_key = custom_api_key if custom_api_key else ("" if is_custom_bool else global_api_key)
    if not is_custom_bool:
        api_key = resolve_env_api_key(provider_id, api_key)

    if not api_key and provider_id != "ollama":
        return {"updated": 0, "skipped": 0, "errors": ["Chave de API nao configurada"]}

    # 1. Fetch models from provider
    models_fetched = []
    fetch_stats: dict = {}
    error_msg = None
    try:
        if provider_id == "groq":
            try:
                models_fetched = await ModelFetcher.fetch_groq(api_key, stats_out=fetch_stats)
            except TypeError:
                models_fetched = await ModelFetcher.fetch_groq(api_key)
        elif provider_id == "openrouter":
            try:
                models_fetched = await ModelFetcher.fetch_openrouter(api_key, stats_out=fetch_stats)
            except TypeError:
                models_fetched = await ModelFetcher.fetch_openrouter(api_key)
        elif provider_id == "gemini":
            models_fetched = await ModelFetcher.fetch_gemini(api_key)
        elif provider_id == "cerebras":
            models_fetched = await ModelFetcher.fetch_cerebras(api_key)
        elif provider_id == "sambanova":
            models_fetched = await ModelFetcher.fetch_sambanova(api_key)
        elif provider_id == "cloudflare":
            account_id = "{account_id}"
            match = re.search(r"/accounts/([^/]+)/ai", base_url)
            if match and match.group(1) != "{account_id}":
                account_id = match.group(1)
            else:
                raise Exception("Cloudflare Account ID nao configurado na URL base")
            models_fetched = await ModelFetcher.fetch_cloudflare(account_id, api_key)
        elif provider_id == "ollama":
            models_fetched = await ModelFetcher.fetch_ollama(base_url, api_key)
        else:
            # generic openai compat provider
            models_fetched = await ModelFetcher.fetch_generic(
                base_url,
                api_key,
                enforce_public_ip=is_custom_bool,
            )
    except Exception as e:
        error_msg = str(e)

    # 2. Write to sync_log
    log_id = str(uuid.uuid4())
    status_str = "error" if error_msg else "ok"
    
    if error_msg:
        await db.execute(
            """INSERT INTO sync_log (id, provider_id, synced_at, models_updated, status, error_msg)
               VALUES (?, ?, datetime('now'), 0, ?, ?)""",
            (log_id, provider_id, status_str, error_msg)
        )
        await db.commit()
        return {"updated": 0, "skipped": 0, "errors": [error_msg]}

    # 3. Update database models
    updated_count = 0
    inserted_count = 0
    skipped_count = 0
    overridden_skipped = 0
    no_longer_free_count = 0
    synced_ids = []

    # Load context registry for fallback values
    registry_models = {}
    try:
        from pathlib import Path
        import json
        registry_path = Path(__file__).parent.parent / "data" / "context_registry.json"
        if registry_path.exists():
            with open(registry_path, "r", encoding="utf-8") as f:
                registry_data = json.load(f)
                registry_models = registry_data.get("models", {})
    except Exception as e:
        logger.error("Error loading context registry during sync:", exc_info=e)

    for item in models_fetched:
        model_name = item["model_name"]
        context_length = item["context_length"]
        
        # Override with registry context if it contains a larger value and is recent enough
        reg_ctx = None
        verified_at = None
        if model_name in registry_models:
            reg = registry_models[model_name]
            reg_ctx = reg.get("context_length")
            verified_at = reg.get("verified_at")
        elif model_name.split('/')[-1] in registry_models:
            reg = registry_models[model_name.split('/')[-1]]
            reg_ctx = reg.get("context_length")
            verified_at = reg.get("verified_at")

        from backend.orchestration.context_window import resolve_context_length
        context_length = resolve_context_length(
            api_context=context_length,
            registry_ctx=reg_ctx,
            verified_at=verified_at,
        )
            
        db_model_id = f"{provider_id}/{model_name}"
        synced_ids.append(db_model_id)

        # Check if the model is overridden
        async with db.execute("SELECT 1 FROM model_overrides WHERE model_id = ?", (db_model_id,)) as cur:
            is_overridden = await cur.fetchone() is not None

        if is_overridden and provider_id != "openrouter":
            skipped_count += 1
            overridden_skipped += 1
            continue

        # Get existing model details to see if context changed
        async with db.execute("SELECT context_length, context_source, enabled, confirmed_free, supports_vision FROM models WHERE id = ?", (db_model_id,)) as cur:
            existing = await cur.fetchone()

        is_auto_free = 1 if (
            (provider_id == "openrouter" and item.get("confirmed_free", model_name.endswith(":free")))
            or provider_id in ("llm7", "agnes", "freetheai", "orcarouter", "inkstone")
            or (provider_id == "bynara" and model_name in ("agnes-2.5-flash", "laguna-s-2.1", "nemotron-3-ultra-free", "nemotron-3.5-lightning-free"))
            or (is_custom_bool and bool(prov_is_free))
        ) else 0
        default_enabled = 1 if (is_custom_bool or is_auto_free) else 0

        fetched_supports_vision = bool(item.get("supports_vision", False))
        new_sv = 1 if fetched_supports_vision else 0

        if existing:
            old_ctx, old_source, old_enabled, old_confirmed_free, old_supports_vision = existing
            should_update_ctx = not is_overridden and (old_ctx != context_length or old_source != 'api')
            should_confirm_free = (is_auto_free == 1 and not old_confirmed_free)
            no_longer_free = provider_id == "openrouter" and old_confirmed_free and not is_auto_free
            should_update_vision = not is_overridden and bool(old_supports_vision) != bool(new_sv)
            if should_update_ctx or should_confirm_free or no_longer_free or should_update_vision:
                new_ctx = context_length if should_update_ctx else old_ctx
                new_source = 'api' if should_update_ctx else old_source
                new_cf = int(not no_longer_free and bool(is_auto_free or old_confirmed_free))
                await db.execute(
                    "UPDATE models SET context_length = ?, context_source = ?, confirmed_free = ?, enabled = ?, supports_vision = ? WHERE id = ?",
                    (new_ctx, new_source, new_cf, 0 if no_longer_free else old_enabled,
                     new_sv if should_update_vision else old_supports_vision, db_model_id),
                )
                if no_longer_free:
                    await db.execute("UPDATE user_model_settings SET enabled = 0 WHERE model_id = ?", (db_model_id,))
                    await db.execute("UPDATE model_quota_status SET confirmed_free = 0 WHERE model_id = ?", (db_model_id,))
                    no_longer_free_count += 1
                updated_count += 1
            else:
                skipped_count += 1
        else:
            # Insert new model!
            display_name = item.get("display_name") or derive_display_name(model_name)
            await db.execute(
                """INSERT INTO models (id, provider_id, name, display_name, context_length, context_source, enabled, confirmed_free, supports_vision, reasoning_control, reasoning_levels, reasoning_default, reasoning_control_source)
                   VALUES (?, ?, ?, ?, ?, 'api', ?, ?, ?, 'none', NULL, NULL, 'unset')""",
                (db_model_id, provider_id, model_name, display_name, context_length, default_enabled, is_auto_free, 1 if fetched_supports_vision else 0)
            )
            if is_custom_bool and owner_user_id:
                await db.execute(
                    """INSERT OR IGNORE INTO user_model_settings (user_id, model_id, enabled)
                       VALUES (?, ?, 1)""",
                    (owner_user_id, db_model_id),
                )
            updated_count += 1
            inserted_count += 1

    # Executa o matching do registry para auto-habilitar modelos recém-sincronizados que sejam confirmados como free
    if not is_custom_bool:
        from backend.free_registry.matcher import match_registry_to_models
        await match_registry_to_models(db)

    # Disables models that are NOT returned by the API (excluding overridden ones)
    # This runs AFTER match_registry to guarantee dead models (e.g. 404 models) stay disabled.
    removed_from_remote_count = 0
    if synced_ids:
        placeholders = ",".join("?" for _ in synced_ids)
        cur_rm = await db.execute(
            f"""UPDATE models 
               SET enabled = 0 
               WHERE provider_id = ? 
                 AND enabled != 0
                 AND id NOT IN ({placeholders}) 
                 AND id NOT IN (SELECT model_id FROM model_overrides)""",
            [provider_id] + synced_ids,
        )
        removed_from_remote_count = max(0, int(cur_rm.rowcount or 0))

    async with db.execute(
        "SELECT COUNT(*) FROM models WHERE provider_id = ? AND enabled = 1",
        (provider_id,),
    ) as cnt_cur:
        cnt_row = await cnt_cur.fetchone()
        active_enabled_count = int(cnt_row[0] or 0) if cnt_row else 0

    sync_report = {
        "provider_id": provider_id,
        "remote_total": int(fetch_stats.get("remote_total", len(models_fetched))),
        "chat_eligible_count": len(models_fetched),
        "imported_or_updated": updated_count,
        "inserted": inserted_count,
        "skipped_unchanged": skipped_count,
        "active_enabled_count": active_enabled_count,
        "excluded": {
            "non_chat_endpoint": int(fetch_stats.get("excluded_non_chat", 0)),
            "inactive": int(fetch_stats.get("excluded_inactive", 0)),
            "paid_or_not_free": int(fetch_stats.get("paid_count", 0)) if provider_id == "openrouter" else 0,
            "no_longer_free": no_longer_free_count,
            "removed_from_remote": removed_from_remote_count,
            "overridden_skipped": overridden_skipped,
        },
    }

    # Record sync log success
    await db.execute(
        """INSERT INTO sync_log (id, provider_id, synced_at, models_updated, status)
           VALUES (?, ?, datetime('now'), ?, ?)""",
        (log_id, provider_id, updated_count, status_str)
    )
    # Update last sync time & structured report in meta table
    import datetime as _dt
    await db.execute(
        "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
        (f"last_sync_{provider_id}", _dt.datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"))
    )
    try:
        await db.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
            (f"last_sync_report_{provider_id}", json.dumps(sync_report, ensure_ascii=False)),
        )
    except Exception:
        pass

    # Semeia model_rankings para modelos novos com qualidade DETERMINÍSTICA
    # (curadoria local ou heurística de família — a mesma base do roteador).
    # Antes (≤ 2026-10) eram sorteados valores aleatórios ('auto-seed'), o que
    # deixava o ranking plano e poluía a escolha do Roteador Inteligente.
    from backend.ranking.scorer import compute_all_scores, persist_scores
    from backend.ranking.sync import seed_missing_rankings
    seeded = await seed_missing_rankings(db)
    if seeded and recompute_scores:
        # Recalculate scores
        scored_models = await compute_all_scores(db)
        await persist_scores(db, scored_models)

    # Classifica novos modelos sincronizados caso estejam unset
    from backend.database import seed_reasoning_controls
    await seed_reasoning_controls(db)

    await db.commit()
    try:
        from backend.ranking.smart_router import invalidate_model_cache
        invalidate_model_cache()
    except Exception:
        pass
    return {"updated": updated_count, "skipped": skipped_count, "errors": [], "sync_report": sync_report}



@router.get("/providers")
async def list_providers(current_user: dict = Depends(get_current_user)):
    db = await get_db()
    try:
        from backend.providers.registry import (

            resolve_env_api_key,
            is_key_sentinel,
        )

        # Global toggle (meta) — ainda usado na UI do topo
        async with db.execute("SELECT value FROM meta WHERE key = 'share_admin_keys'") as cur:
            row_meta = await cur.fetchone()
            share_admin_keys_global = row_meta[0] == "true" if row_meta else False

        async with db.execute(
            """SELECT p.id, p.name, p.base_url,
                      CASE WHEN k.api_key IS NOT NULL AND TRIM(k.api_key) != '' THEN 1 ELSE 0 END as has_personal_key,
                      COALESCE(ups.enabled, p.enabled) as enabled, p.is_free,
                      NULLIF(TRIM(k.api_key), '') as active_key,
                      0 as share_admin_key,
                      k.account_id,
                      COALESCE(p.is_custom, 0) as is_custom
               FROM providers p
               LEFT JOIN user_api_keys k ON k.provider_id = p.id AND k.user_id = ?
               LEFT JOIN user_provider_settings ups ON ups.provider_id = p.id AND ups.user_id = ?
               WHERE p.id != 'free_registry'
                 AND (p.owner_user_id IS NULL OR p.owner_user_id = ?)
               ORDER BY p.name""",
            (current_user["id"], current_user["id"], current_user["id"]),
        ) as cur:
            providers = await cur.fetchall()

        sync_meta_at: dict[str, str] = {}
        sync_meta_reports: dict[str, dict] = {}
        try:
            async with db.execute("SELECT key, value FROM meta WHERE key LIKE 'last_sync_%'") as cur:
                for m_key, m_val in await cur.fetchall():
                    if m_key.startswith("last_sync_report_") and m_val:
                        pid_k = m_key[len("last_sync_report_"):]
                        try:
                            sync_meta_reports[pid_k] = json.loads(m_val)
                        except Exception:
                            pass
                    elif m_key.startswith("last_sync_") and m_val:
                        pid_k = m_key[len("last_sync_"):]
                        sync_meta_at[pid_k] = m_val
        except Exception:
            pass

        result = []
        for p in providers:
            pid = p[0]
            has_personal_key = bool(p[3])
            active_key = (p[6] or "").strip()
            share_admin_key = bool(p[7])
            account_id = (p[8] or "").strip() if len(p) > 8 and p[8] else ""
            is_custom = bool(p[9]) if len(p) > 9 else False
            # Sentinela "free" no DB não é chave real — resolve via env (ZenMux etc.)
            if is_key_sentinel(active_key):
                active_key = ""
            is_shared = False

            if not active_key and not is_custom:
                if pid == "zenmux" and current_user.get("role") == "admin":
                    active_key = resolve_env_api_key(pid, None)
                elif pid in ("orcarouter", "bynara", "freetheai", "llm7", "inkstone"):
                    active_key = resolve_env_api_key(pid, None)

            has_usable_key = bool(active_key) or pid == "ollama"

            # Mask API Key
            masked_key = ""
            if active_key:
                if len(active_key) <= 8:
                    masked_key = "***"
                else:
                    masked_key = f"{active_key[:6]}...{active_key[-4:]}"

            async with db.execute(
                """SELECT m.id, m.display_name, COALESCE(ums.enabled, m.enabled) as enabled,
                          m.context_length, m.context_source, m.confirmed_free, m.supports_vision,
                          m.reasoning_control, m.reasoning_levels, m.reasoning_default, m.reasoning_control_source
                   FROM models m
                   LEFT JOIN user_model_settings ums ON ums.model_id = m.id AND ums.user_id = ?
                   WHERE m.provider_id = ?
                   ORDER BY m.display_name""",
                (current_user["id"], pid),
            ) as cur:
                models = await cur.fetchall()
            result.append({
                "id": pid,
                "name": p[1],
                "base_url": p[2],
                "has_key": has_usable_key,
                "has_personal_key": has_personal_key,
                "account_id": account_id,
                "is_shared": is_shared,
                "share_admin_key": share_admin_key,
                "share_admin_keys_global": share_admin_keys_global,
                "enabled": bool(p[4]),
                "is_free": bool(p[5]),
                "is_custom": is_custom,
                "masked_key": masked_key,
                "last_sync_at": sync_meta_at.get(pid),
                "last_sync_report": sync_meta_reports.get(pid),
                "models": [
                    {
                        "id": m[0],
                        "display_name": m[1],
                        "enabled": bool(m[2]),
                        "context_length": m[3],
                        "context_source": m[4],
                        "confirmed_free": bool(m[5]),
                        "supports_vision": bool(m[6]) if len(m) > 6 else False,
                        "reasoning_control": m[7] if len(m) > 7 and m[7] else "none",
                        "reasoning_levels": parse_reasoning_levels(m[8]) if len(m) > 8 else None,
                        "reasoning_default": m[9] if len(m) > 9 else None,
                        "reasoning_control_source": m[10] if len(m) > 10 and m[10] else "unset",
                    }
                    for m in models
                ],
            })
        return result
    finally:
        await db.close()


@router.get("/models")
async def list_all_models(current_user: dict = Depends(get_current_user)):
    """Returns only enabled models from enabled providers (for chat selector).
    Includes ranking data (nexuslocal_score, popularity_rank, quality_score) and quota_status.
    """
    db = await get_db()
    try:
        # Pega a config de hide_unconfirmed
        async with db.execute("SELECT value FROM meta WHERE key = 'free_registry_hide_unconfirmed'") as cur:
            row = await cur.fetchone()
            hide_unconfirmed = row[0] == "true" if row else True

        # Chave utilizável: pessoal, provedores gratuitos compartilhados (OrcaRouter, Bynara),
        # ollama, ou provedor gratuito com chave global configurada.
        # Regra compartilhada com GET /api/ranking (backend/ranking/availability.py).
        from backend.ranking.availability import USABLE_KEY_CONDITION_SQL as key_condition

        query = f"""SELECT m.id, m.display_name, m.context_length,
                      p.id as provider_id, p.name as provider_name,
                      r.nexuslocal_score, r.popularity_rank, r.quality_score,
                      COALESCE(q.status, 'available') as quota_status,
                      COALESCE((SELECT COUNT(*) FROM model_usage_log WHERE model_id = m.id), 0) as internal_usage_count,
                      q.known_rpm, q.known_rpd, q.current_minute_count, q.current_day_count,
                      m.confirmed_free, p.is_free,
                      COALESCE(m.supports_vision, 0) as supports_vision,
                      COALESCE(m.reasoning_control, 'none') as reasoning_control,
                      m.reasoning_levels,
                      m.reasoning_default,
                      COALESCE(m.reasoning_control_source, 'unset') as reasoning_control_source
               FROM models m
               JOIN providers p ON p.id = m.provider_id
               LEFT JOIN user_api_keys k ON k.provider_id = p.id AND k.user_id = ?
               LEFT JOIN user_provider_settings ups ON ups.provider_id = p.id AND ups.user_id = ?
               LEFT JOIN user_model_settings ums ON ums.model_id = m.id AND ums.user_id = ?
               LEFT JOIN model_rankings r ON r.model_id = m.id
               LEFT JOIN model_quota_status q ON q.model_id = m.id
               WHERE COALESCE(ums.enabled, m.enabled) = 1
                 AND COALESCE(ups.enabled, p.enabled) = 1
                 AND (p.owner_user_id IS NULL OR p.owner_user_id = ?)
                 AND {key_condition}
               ORDER BY COALESCE(r.nexuslocal_score, -1) DESC, p.name, m.display_name"""

        async with db.execute(query, (current_user["id"], current_user["id"], current_user["id"], current_user["id"])) as cur:
            rows = await cur.fetchall()
            
        sync_meta_at: dict[str, str] = {}
        sync_meta_reports: dict[str, dict] = {}
        try:
            async with db.execute("SELECT key, value FROM meta WHERE key LIKE 'last_sync_%'") as cur:
                for m_key, m_val in await cur.fetchall():
                    if m_key.startswith("last_sync_report_") and m_val:
                        pid_k = m_key[len("last_sync_report_"):]
                        try:
                            sync_meta_reports[pid_k] = json.loads(m_val)
                        except Exception:
                            pass
                    elif m_key.startswith("last_sync_") and m_val:
                        pid_k = m_key[len("last_sync_"):]
                        sync_meta_at[pid_k] = m_val
        except Exception:
            pass

        result = []
        for r in rows:
            confirmed_free = bool(r[14])
            is_free_provider = bool(r[15])
            
            # Se for um provedor free e hide_unconfirmed estiver ativo, filtra os não confirmados.
            # OpenRouter é exceção: o catálogo traz pricing oficial (fix 112a6f5), então
            # modelos pagos habilitados não devem ser escondidos mesmo sem confirmed_free.
            if hide_unconfirmed and is_free_provider and not confirmed_free and r[3] != "openrouter":
                continue

            reasoning_levels_val = parse_reasoning_levels(r[18]) if len(r) > 18 else None
                
            result.append({
                "id": r[0], "display_name": r[1], "context_length": r[2],
                "provider_id": r[3], "provider_name": r[4],
                "nexuslocal_score": r[5],
                "popularity_rank": r[6],
                "quality_score": r[7],
                "quota_status": r[8],
                "internal_usage_count": r[9],
                "known_rpm": r[10],
                "known_rpd": r[11],
                "current_minute_count": r[12],
                "current_day_count": r[13],
                "supports_vision": bool(r[16]),
                "reasoning_control": r[17] or "none",
                "reasoning_levels": reasoning_levels_val,
                "reasoning_default": r[19],
                "reasoning_control_source": r[20] or "unset",
            })
        return result
    finally:
        await db.close()



@router.post("/providers", status_code=201)
async def create_custom_provider(body: CustomProviderCreate, current_user: dict = Depends(get_current_user)):
    name = (body.name or "").strip()
    if len(name) < 2 or len(name) > 60:
        raise HTTPException(status_code=400, detail="O nome do provedor deve ter entre 2 e 60 caracteres.")
    api_key = (body.api_key or "").strip()
    if not api_key:
        raise HTTPException(status_code=400, detail="A chave de API é obrigatória.")
    try:
        base_url = await validate_custom_base_url(body.base_url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    manual_model_id = (body.manual_model_id or "").strip() or None
    user_id = current_user["id"]
    is_free_val = 1 if body.is_free else 0

    db = await get_db()
    try:
        async with db.execute(
            """SELECT id FROM providers
               WHERE owner_user_id = ? AND COALESCE(is_custom, 0) = 1 AND RTRIM(base_url, '/') = ?""",
            (user_id, base_url),
        ) as cur:
            if await cur.fetchone():
                raise HTTPException(
                    status_code=409,
                    detail="Você já possui um provedor privado cadastrado com esta URL base.",
                )

        base_pid = make_custom_provider_id(user_id, name)
        provider_id = base_pid
        suffix = 2
        while True:
            async with db.execute("SELECT 1 FROM providers WHERE id = ?", (provider_id,)) as cur:
                if not await cur.fetchone():
                    break
            provider_id = f"{base_pid}-{suffix}"
            suffix += 1

        await db.execute(
            """INSERT INTO providers (id, name, base_url, api_key, enabled, is_free, is_local, share_admin_key, owner_user_id, is_custom)
               VALUES (?, ?, ?, '', 1, ?, 0, 0, ?, 1)""",
            (provider_id, name, base_url, is_free_val, user_id),
        )
        await db.execute(
            """INSERT INTO user_api_keys (user_id, provider_id, api_key)
               VALUES (?, ?, ?)
               ON CONFLICT(user_id, provider_id) DO UPDATE SET api_key = excluded.api_key""",
            (user_id, provider_id, api_key),
        )
        await db.execute(
            """INSERT INTO user_provider_settings (user_id, provider_id, enabled)
               VALUES (?, ?, 1)
               ON CONFLICT(user_id, provider_id) DO UPDATE SET enabled = 1""",
            (user_id, provider_id),
        )
        await db.commit()

        sync_result = await sync_provider_models(provider_id, db, custom_api_key=api_key)
        sync_warning = "; ".join(sync_result.get("errors", [])) if sync_result.get("errors") else None

        if manual_model_id:
            db_model_id = f"{provider_id}/{manual_model_id}"
            async with db.execute("SELECT 1 FROM models WHERE id = ?", (db_model_id,)) as cur:
                exists = await cur.fetchone() is not None
            if not exists:
                display_name = derive_display_name(manual_model_id)
                await db.execute(
                    """INSERT INTO models (id, provider_id, name, display_name, context_length, context_source, enabled, confirmed_free, supports_vision, reasoning_control, reasoning_levels, reasoning_default, reasoning_control_source)
                       VALUES (?, ?, ?, ?, 8192, 'manual', 1, ?, 0, 'none', NULL, NULL, 'unset')""",
                    (db_model_id, provider_id, manual_model_id, display_name, is_free_val),
                )
                await db.execute(
                    """INSERT OR IGNORE INTO user_model_settings (user_id, model_id, enabled)
                       VALUES (?, ?, 1)""",
                    (user_id, db_model_id),
                )
                await db.commit()

        try:
            from backend.ranking.smart_router import invalidate_model_cache
            invalidate_model_cache()
        except Exception:
            pass

        async with db.execute(
            "SELECT COUNT(*) FROM models WHERE provider_id = ?",
            (provider_id,),
        ) as cur:
            cnt_row = await cur.fetchone()
            models_count = int(cnt_row[0] or 0) if cnt_row else 0

        masked_key = "***" if len(api_key) <= 8 else f"{api_key[:6]}...{api_key[-4:]}"
        return {
            "ok": True,
            "provider": {
                "id": provider_id,
                "name": name,
                "base_url": base_url,
                "enabled": True,
                "is_free": bool(is_free_val),
                "is_custom": True,
                "has_key": True,
                "has_personal_key": True,
                "masked_key": masked_key,
                "models_count": models_count,
            },
            "sync_result": sync_result,
            "sync_warning": sync_warning,
        }
    finally:
        await db.close()


@router.delete("/providers/{provider_id}")
async def delete_custom_provider(provider_id: str, current_user: dict = Depends(get_current_user)):
    db = await get_db()
    try:
        row = await _fetch_provider_meta(db, provider_id)
        if not row or not bool(row[2]) or row[1] != current_user["id"]:
            raise HTTPException(status_code=404, detail="Provedor não encontrado.")

        async with db.execute("SELECT id FROM models WHERE provider_id = ?", (provider_id,)) as cur:
            model_ids = [r[0] for r in await cur.fetchall()]

        if model_ids:
            placeholders = ",".join("?" for _ in model_ids)
            for tbl in ("user_model_settings", "model_rankings", "model_quota_status", "model_overrides"):
                try:
                    await db.execute(f"DELETE FROM {tbl} WHERE model_id IN ({placeholders})", tuple(model_ids))
                except Exception:
                    pass

        await db.execute("DELETE FROM user_api_keys WHERE provider_id = ?", (provider_id,))
        await db.execute("DELETE FROM user_provider_settings WHERE provider_id = ?", (provider_id,))
        await db.execute("DELETE FROM models WHERE provider_id = ?", (provider_id,))
        await db.execute("DELETE FROM providers WHERE id = ?", (provider_id,))
        await db.execute(
            "DELETE FROM meta WHERE key IN (?, ?)",
            (f"last_sync_{provider_id}", f"last_sync_report_{provider_id}"),
        )
        await db.commit()
        try:
            from backend.ranking.smart_router import invalidate_model_cache
            invalidate_model_cache()
        except Exception:
            pass
        return {"ok": True}
    finally:
        await db.close()


@router.patch("/providers/{provider_id}")
async def update_provider(provider_id: str, body: ProviderUpdate, current_user: dict = Depends(get_current_user)):
    db = await get_db()
    try:
        prov_row = await _fetch_provider_meta(db, provider_id)
        _ensure_provider_accessible(prov_row, current_user["id"])
        is_custom = bool(prov_row[2])
        is_owner = prov_row[1] == current_user["id"]

        should_sync = False
        if body.name is not None:
            if not (is_custom and is_owner):
                raise HTTPException(status_code=403, detail="Apenas o dono pode renomear um provedor privado.")
            clean_name = body.name.strip()
            if len(clean_name) < 2 or len(clean_name) > 60:
                raise HTTPException(status_code=400, detail="O nome do provedor deve ter entre 2 e 60 caracteres.")
            await db.execute(
                "UPDATE providers SET name = ? WHERE id = ?",
                (clean_name, provider_id),
            )
        if body.base_url is not None:
            if is_custom and is_owner:
                try:
                    new_base_url = await validate_custom_base_url(body.base_url)
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail=str(exc))
                await db.execute(
                    "UPDATE providers SET base_url = ? WHERE id = ?",
                    (new_base_url, provider_id),
                )
            else:
                if current_user.get("role") != "admin":
                    raise HTTPException(status_code=403, detail="Apenas administradores podem alterar a URL base do provedor.")
                await db.execute(
                    "UPDATE providers SET base_url = ? WHERE id = ?",
                    (body.base_url, provider_id),
                )
        if body.api_key is not None and body.api_key.strip():
            # Insere ou atualiza na tabela user_api_keys
            acc_id = None
            if provider_id == "cloudflare":
                cf_url = body.base_url or ""
                import re
                m = re.search(r"/accounts/([^/]+)/ai", cf_url)
                if m:
                    acc_id = m.group(1)
            await db.execute(
                """INSERT INTO user_api_keys (user_id, provider_id, api_key, account_id)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(user_id, provider_id) DO UPDATE SET
                       api_key = excluded.api_key,
                       account_id = COALESCE(excluded.account_id, user_api_keys.account_id)""",
                (current_user["id"], provider_id, body.api_key.strip(), acc_id),
            )
            should_sync = True
        if body.enabled is not None:
            enabled_val = 1 if body.enabled else 0
            await db.execute(
                """INSERT INTO user_provider_settings (user_id, provider_id, enabled)
                   VALUES (?, ?, ?)
                   ON CONFLICT(user_id, provider_id) DO UPDATE SET enabled = excluded.enabled""",
                (current_user["id"], provider_id, enabled_val),
            )
            if current_user.get("role") == "admin" or (is_custom and is_owner):
                await db.execute(
                    "UPDATE providers SET enabled = ? WHERE id = ?",
                    (enabled_val, provider_id),
                )
            try:
                from backend.ranking.smart_router import invalidate_model_cache
                invalidate_model_cache()
            except Exception:
                pass
        await db.commit()

        if should_sync and body.api_key is not None:
            await sync_provider_models(provider_id, db, custom_api_key=body.api_key.strip())
        return {"ok": True}
    finally:
        await db.close()


@router.patch("/models/{model_id:path}")
async def toggle_model(model_id: str, body: ModelUpdate, current_user: dict = Depends(get_current_user)):
    db = await get_db()
    try:
        async with db.execute(
            """SELECT p.id, p.owner_user_id, COALESCE(p.is_custom, 0)
               FROM models m JOIN providers p ON p.id = m.provider_id
               WHERE m.id = ?""",
            (model_id,),
        ) as cur:
            owner_row = await cur.fetchone()
        if not owner_row:
            raise HTTPException(status_code=404, detail="Modelo não encontrado.")
        model_owner_id = owner_row[1]
        is_custom_model = bool(owner_row[2])
        if model_owner_id and model_owner_id != current_user["id"]:
            raise HTTPException(status_code=404, detail="Modelo não encontrado.")

        if (
            body.context_length is not None
            or body.reasoning_control is not None
            or body.reasoning_levels is not None
            or body.reasoning_default is not None
            or body.reasoning_control_source is not None
        ) and current_user.get("role") != "admin" and not (is_custom_model and model_owner_id == current_user["id"]):
            raise HTTPException(status_code=403, detail="Apenas administradores podem alterar configurações avançadas de modelo.")

        if body.enabled is not None:
            enabled_val = 1 if body.enabled else 0
            await db.execute(
                """INSERT INTO user_model_settings (user_id, model_id, enabled)
                   VALUES (?, ?, ?)
                   ON CONFLICT(user_id, model_id) DO UPDATE SET enabled = excluded.enabled""",
                (current_user["id"], model_id, enabled_val),
            )
            if current_user.get("role") == "admin" or (is_custom_model and model_owner_id == current_user["id"]):
                await db.execute(
                    "UPDATE models SET enabled = ? WHERE id = ?",
                    (enabled_val, model_id),
                )
        if body.context_length is not None:
            await db.execute(
                """INSERT INTO model_overrides (model_id, context_length)
                   VALUES (?, ?)
                   ON CONFLICT(model_id) DO UPDATE SET context_length=excluded.context_length, set_at=datetime('now')""",
                (model_id, body.context_length),
            )
            await db.execute(
                "UPDATE models SET context_length = ?, context_source = 'user' WHERE id = ?",
                (body.context_length, model_id),
            )
        if (
            body.reasoning_control is not None
            or body.reasoning_levels is not None
            or body.reasoning_default is not None
            or body.reasoning_control_source is not None
        ):
            levels_json = json.dumps(body.reasoning_levels) if body.reasoning_levels is not None else None
            source = body.reasoning_control_source or "admin"
            await db.execute(
                """UPDATE models
                   SET reasoning_control = COALESCE(?, reasoning_control),
                       reasoning_levels = COALESCE(?, reasoning_levels),
                       reasoning_default = COALESCE(?, reasoning_default),
                       reasoning_control_source = ?
                   WHERE id = ?""",
                (body.reasoning_control, levels_json, body.reasoning_default, source, model_id),
            )
        await db.commit()
        try:
            from backend.ranking.smart_router import invalidate_model_cache
            invalidate_model_cache()
        except Exception:
            pass
        return {"ok": True}
    finally:
        await db.close()

@router.post("/models/{model_id:path}/confirm-free")
async def confirm_model_free(model_id: str, current_user: dict = Depends(require_admin)):
    db = await get_db()
    try:
        # Update models table
        await db.execute(
            "UPDATE models SET confirmed_free = 1 WHERE id = ?",
            (model_id,)
        )
        # Update or insert into model_quota_status
        await db.execute(
            """INSERT INTO model_quota_status (model_id, registry_source, confirmed_free) 
               VALUES (?, 'manual', 1)
               ON CONFLICT(model_id) DO UPDATE SET registry_source = 'manual', confirmed_free = 1""",
            (model_id,)
        )
        await db.commit()
        try:
            from backend.ranking.smart_router import invalidate_model_cache
            invalidate_model_cache()
        except Exception:
            pass
        return {"ok": True}
    finally:
        await db.close()


@router.post("/providers/{provider_id}/models/toggle")
async def toggle_all_provider_models(provider_id: str, body: ModelToggle, current_user: dict = Depends(get_current_user)):
    db = await get_db()
    try:
        prov_row = await _fetch_provider_meta(db, provider_id)
        _ensure_provider_accessible(prov_row, current_user["id"])
        is_custom = bool(prov_row[2])
        is_owner = prov_row[1] == current_user["id"]

        enabled_val = 1 if body.enabled else 0
        # OpenRouter has a mixed catalog. Paid models require an individual opt-in.
        eligible = "provider_id = ?"
        if body.enabled and provider_id == "openrouter":
            eligible += " AND confirmed_free = 1"
        await db.execute(
            f"""INSERT INTO user_model_settings (user_id, model_id, enabled)
               SELECT ?, id, ? FROM models WHERE {eligible}
               ON CONFLICT(user_id, model_id) DO UPDATE SET enabled = excluded.enabled""",
            (current_user["id"], enabled_val, provider_id),
        )
        if current_user.get("role") == "admin" or (is_custom and is_owner):
            await db.execute(
                f"UPDATE models SET enabled = ? WHERE {eligible}",
                (enabled_val, provider_id),
            )
        await db.commit()
        try:
            from backend.ranking.smart_router import invalidate_model_cache
            invalidate_model_cache()
        except Exception:
            pass
        return {"ok": True}
    except HTTPException:
        raise
    except Exception:
        logger.exception("[admin] Erro interno ao processar solicitação")
        raise HTTPException(status_code=500, detail="Erro interno ao processar a solicitação.")
    finally:
        await db.close()


@router.post("/providers/sync")
async def sync_all_providers(current_user: dict = Depends(get_current_user)):
    db = await get_db()
    try:
        # Pega todos os providers ativos visíveis para o usuário
        async with db.execute(
            "SELECT id FROM providers WHERE enabled = 1 AND (owner_user_id IS NULL OR owner_user_id = ?)",
            (current_user["id"],),
        ) as cur:
            providers = await cur.fetchall()
            
        failed_providers = []
        for p in providers:
            pid = p[0]
            # Tenta ler a chave do usuário para esse provider
            async with db.execute(
                "SELECT api_key FROM user_api_keys WHERE user_id = ? AND provider_id = ?",
                (current_user["id"], pid),
            ) as key_cur:
                key_row = await key_cur.fetchone()
            
            api_key = key_row[0] if key_row else None
            if api_key:
                result = await sync_provider_models(pid, db, custom_api_key=api_key)
                if result["errors"]:
                    failed_providers.append(pid)
        return {"ok": not failed_providers, "failed_providers": failed_providers}
    except Exception:
        logger.exception("[admin] Erro interno ao processar solicitação")
        raise HTTPException(status_code=500, detail="Erro interno ao processar a solicitação.")
    finally:
        await db.close()


@router.post("/providers/{provider_id}/sync")
async def sync_provider(provider_id: str, current_user: dict = Depends(get_current_user)):
    db = await get_db()
    try:
        prov_row = await _fetch_provider_meta(db, provider_id)
        _ensure_provider_accessible(prov_row, current_user["id"])
        async with db.execute(
            "SELECT api_key FROM user_api_keys WHERE user_id = ? AND provider_id = ?",
            (current_user["id"], provider_id),
        ) as cur:
            row = await cur.fetchone()
        
        api_key = row[0] if row else None
        result = await sync_provider_models(provider_id, db, custom_api_key=api_key)
    except HTTPException:
        raise
    except Exception:
        logger.exception("[admin] Erro interno ao processar solicitação")
        raise HTTPException(status_code=500, detail="Erro interno ao processar a solicitação.")
    finally:
        await db.close()
    if result["errors"]:
        raise HTTPException(status_code=502, detail="Não foi possível sincronizar o catálogo do provedor.")
    return {"ok": True, **result}


@router.post("/providers/{provider_id}/sync-models")
async def sync_models_endpoint(provider_id: str, current_user: dict = Depends(get_current_user)):
    db = await get_db()
    try:
        prov_row = await _fetch_provider_meta(db, provider_id)
        _ensure_provider_accessible(prov_row, current_user["id"])
        async with db.execute(
            "SELECT api_key FROM user_api_keys WHERE user_id = ? AND provider_id = ?",
            (current_user["id"], provider_id),
        ) as cur:
            row = await cur.fetchone()
            
        api_key = row[0] if row else None
        res = await sync_provider_models(provider_id, db, custom_api_key=api_key)
        return res
    except HTTPException:
        raise
    except Exception:
        logger.exception("[admin] Erro interno ao processar solicitação")
        raise HTTPException(status_code=500, detail="Erro interno ao processar a solicitação.")
    finally:
        await db.close()


@router.get("/free-registry/config")
async def get_free_registry_config(current_user: dict = Depends(get_current_user)):
    db = await get_db()
    try:
        # Padrões se não existirem
        config = {
            "last_updated": None,
            "threshold": 85,
            "hide_unconfirmed": True
        }
        async with db.execute("SELECT key, value FROM meta WHERE key IN ('free_registry_last_updated', 'free_registry_threshold', 'free_registry_hide_unconfirmed')") as cur:
            rows = await cur.fetchall()
            for r in rows:
                if r[0] == "free_registry_last_updated":
                    config["last_updated"] = r[1]
                elif r[0] == "free_registry_threshold":
                    config["threshold"] = int(r[1])
                elif r[0] == "free_registry_hide_unconfirmed":
                    config["hide_unconfirmed"] = r[1] == "true"
        return config
    finally:
        await db.close()

@router.patch("/free-registry/config")
async def update_free_registry_config(body: FreeRegistryConfigUpdate, current_user: dict = Depends(require_admin)):
    db = await get_db()
    try:
        if body.threshold is not None:
            await db.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('free_registry_threshold', ?)",
                (str(body.threshold),)
            )
        if body.hide_unconfirmed is not None:
            await db.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('free_registry_hide_unconfirmed', ?)",
                ("true" if body.hide_unconfirmed else "false",)
            )
        await db.commit()
        return {"ok": True}
    finally:
        await db.close()

@router.post("/free-registry/sync")
async def trigger_free_registry_sync(current_user: dict = Depends(require_admin)):
    db = await get_db()
    try:
        res = await sync_free_registry(db)
        return res
    except Exception:
        logger.exception("[admin] Erro interno ao processar solicitação")
        raise HTTPException(status_code=500, detail="Erro interno ao processar a solicitação.")
    finally:
        await db.close()

# ── Gerenciamento de Usuários (Apenas Admin) ──────────────────────────
class FamilyUserCreate(BaseModel):
    username: str
    password: str
    email: Optional[str] = None
    phone: Optional[str] = None


class FamilyPasswordReset(BaseModel):
    password: str


class FamilyProviderKey(BaseModel):
    api_key: str


@router.post("/users", status_code=201)
async def create_family_user(body: FamilyUserCreate, current_user: dict = Depends(require_admin)):
    username = body.username.strip().lower()
    email = body.email.strip().lower() if body.email else None
    phone = body.phone.strip() if body.phone else None
    if not username or not body.password.strip():
        raise HTTPException(status_code=400, detail="Usuário e senha são obrigatórios.")

    db = await get_db()
    try:
        async with db.execute("SELECT id FROM users WHERE username = ?", (username,)) as cur:
            if await cur.fetchone():
                raise HTTPException(status_code=400, detail="Este nome de usuário já está cadastrado.")
        if email:
            async with db.execute("SELECT id FROM users WHERE email = ?", (email,)) as cur:
                if await cur.fetchone():
                    raise HTTPException(status_code=400, detail="Este endereço de e-mail já está cadastrado.")
        user_id = str(uuid.uuid4())
        await db.execute(
            """INSERT INTO users (id, username, password_hash, email, phone, role)
               VALUES (?, ?, ?, ?, ?, 'user')""",
            (user_id, username, hash_password(body.password), email, phone),
        )
        await db.commit()
        return {
            "user": {
                "id": user_id,
                "username": username,
                "email": email,
                "phone": phone,
                "role": "user",
            }
        }
    finally:
        await db.close()


@router.patch("/users/{user_id}/password")
async def reset_family_password(
    user_id: str,
    body: FamilyPasswordReset,
    current_user: dict = Depends(require_admin),
):
    if not body.password.strip():
        raise HTTPException(status_code=400, detail="Senha vazia.")
    db = await get_db()
    try:
        async with db.execute("SELECT id FROM users WHERE id = ?", (user_id,)) as cur:
            if not await cur.fetchone():
                raise HTTPException(status_code=404, detail="Usuário não encontrado.")
        await db.execute(
            "UPDATE users SET password_hash = ? WHERE id = ?",
            (hash_password(body.password), user_id),
        )
        await db.commit()
        return {"ok": True}
    finally:
        await db.close()


@router.put("/users/{user_id}/providers/{provider_id}/key")
async def set_family_provider_key(
    user_id: str,
    provider_id: str,
    body: FamilyProviderKey,
    current_user: dict = Depends(require_admin),
):
    key = body.api_key.strip()
    if not key:
        raise HTTPException(status_code=400, detail="Chave vazia.")
    db = await get_db()
    try:
        async with db.execute("SELECT id FROM users WHERE id = ?", (user_id,)) as cur:
            if not await cur.fetchone():
                raise HTTPException(status_code=404, detail="Usuário não encontrado.")
        async with db.execute(
            "SELECT id, owner_user_id FROM providers WHERE id = ?",
            (provider_id,),
        ) as cur:
            prov_row = await cur.fetchone()
            if not prov_row or (prov_row[1] and prov_row[1] != user_id):
                raise HTTPException(status_code=404, detail="Provedor não encontrado.")
        await db.execute(
            """INSERT INTO user_api_keys (user_id, provider_id, api_key)
               VALUES (?, ?, ?)
               ON CONFLICT(user_id, provider_id) DO UPDATE SET api_key = excluded.api_key""",
            (user_id, provider_id, key),
        )
        await db.commit()
        return {"ok": True}
    finally:
        await db.close()


@router.get("/users")
async def list_users(current_user: dict = Depends(require_admin)):
        
    db = await get_db()
    try:
        async with db.execute(
            "SELECT id, username, email, phone, role, created_at FROM users ORDER BY username"
        ) as cur:
            rows = await cur.fetchall()
        return [
            {
                "id": r[0],
                "username": r[1],
                "email": r[2],
                "phone": r[3],
                "role": r[4],
                "created_at": r[5]
            }
            for r in rows
        ]
    finally:
        await db.close()


@router.delete("/users/{user_id}")
async def delete_user(user_id: str, current_user: dict = Depends(require_admin)):
        
    if current_user["id"] == user_id:
        raise HTTPException(status_code=400, detail="Você não pode excluir a sua própria conta de administrador.")

    db = await get_db()
    try:
        # Verifica se o usuário existe
        async with db.execute("SELECT id FROM users WHERE id = ?", (user_id,)) as cur:
            row = await cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Usuário não encontrado.")

        # Deleta o usuário (conversas e chaves são deletadas via ON DELETE CASCADE no SQLite)
        await db.execute("DELETE FROM users WHERE id = ?", (user_id,))
        await db.commit()
        invalidate_user_state_cache(user_id)  # tokens ainda válidos passam a ser rejeitados
        return {"ok": True}
    finally:
        await db.close()


class ShareConfigUpdate(BaseModel):
    share_admin_keys: bool


@router.get("/providers/share-config")
async def get_share_config(current_user: dict = Depends(get_current_user)):
    db = await get_db()
    try:
        async with db.execute("SELECT value FROM meta WHERE key = 'share_admin_keys'") as cur:
            row = await cur.fetchone()
            share_enabled = row[0] == "true" if row else False
        return {"share_admin_keys": share_enabled}
    finally:
        await db.close()


@router.post("/providers/share-config")
async def update_share_config(body: ShareConfigUpdate, current_user: dict = Depends(require_admin)):
    """Compartilhamento desligado. O pedido é recusado."""
    raise HTTPException(
        status_code=403,
        detail="Compartilhamento de chaves está desligado. Cada usuário usa a própria chave.",
    )


@router.get("/benchmark/stats")
async def get_benchmark_stats(task_type: Optional[str] = None, current_user: dict = Depends(require_admin)):
    """Retorna estatísticas agregadas de benchmarking por tipo de tarefa (Plano 09)."""
    from backend.metrics import task_benchmark_manager
    stats = task_benchmark_manager.get_aggregated_stats(task_type)
    return {"benchmark_stats": stats}


@router.get("/rate-limits")
async def get_rate_limits_status(current_user: dict = Depends(require_admin)):
    """Retorna o status em tempo real dos buckets de rate limit em RAM (Plano 16)."""
    from backend.ranking.token_bucket import token_bucket_manager
    return {"rate_limits": token_bucket_manager.get_status()}

