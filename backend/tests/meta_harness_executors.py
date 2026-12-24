"""Executores dos casos Meta-Harness (etapa 01).

Cada executor chama um ponto de entrada REAL do produto (pré-roteador,
``_resolve_turn_evidence``, memória, anexos, failover, Fusion, WS) com
provedores/redes falsos e devolve um registo da allowlist de
``meta_harness_core``: decisão em enum, eventos ordenados (seq/stage/state),
contagens de chamadas dos fakes, tokens nulos e durações de um relógio fake
determinístico via ``RequestContext.record_phase``. Nenhum executor lê o
banco de produção: cada um monta um SQLite descartável sob o seu workdir.
"""
from __future__ import annotations

import asyncio
import time
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from backend.context.request_context import RequestContext
from backend.tests.fakes.proactive import FakeSocket
from backend.tests import meta_harness_core as core


class FakeClock:
    """Relógio determinístico: só avança quando o executor manda."""

    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t

    def advance_ms(self, ms: float) -> float:
        start = self.t
        self.t += ms / 1000.0
        return start


def _stage(ctx: RequestContext, clock: FakeClock, name: str, ms: float, stages: list[tuple[str, str]]) -> None:
    start = clock.advance_ms(ms)
    ctx.record_phase(name, start)
    stages.append((name, "completed"))


def _record(case: dict, decision: str, stages: list[tuple[str, str]], calls: dict,
            durations: dict, source_url=None, result: str = "pass", reason_code: str = "ok",
            shadow: dict | None = None) -> dict:
    exp_calls = case.get("expect", {}).get("calls", {})
    exp_stages = [s for s, _ in stages]
    if result == "pass":
        if case.get("expect", {}).get("decision") != decision:
            result = "fail"
        if exp_stages != case.get("expect", {}).get("event_stages", exp_stages):
            result = "fail"
        for key, expected in exp_calls.items():
            if calls.get(key) != expected:
                result = "fail"
        exp_source = case.get("expect", {}).get("source_url")
        if exp_source is not None and source_url != exp_source:
            result = "fail"
    record = {
        "case_id": case["id"],
        "split": case.get("split", "dev"),
        "category": case["category"],
        "language": case["language"],
        "decision": decision,
        "result": result,
        "reason_code": reason_code if result == "pass" else "expectation_mismatch",
        "events": [{"seq": i + 1, "stage": s, "state": st} for i, (s, st) in enumerate(stages)],
        "source_url": source_url,
        "calls": {k: int(calls.get(k, 0)) for k in ("provider", "web", "tool", "aux")},
        # Política do turno em sombra (etapa 02, formato v2): só enums/
        # contagens, sem texto. Proposta inicial, ação observada (tentativas)
        # e desfecho por tentativa ficam separados; "decision" segue sendo a
        # decisão granular efetiva do caso. ``shadow_action``/``shadow_reason``
        # são aliases legados da proposta (leitores v1).
        "shadow_version": (shadow or {}).get("version"),
        "shadow_action": (shadow or {}).get("proposed_action") or (shadow or {}).get("action"),
        "shadow_reason": (shadow or {}).get("proposed_reason") or (shadow or {}).get("reason"),
        "shadow_budget": (shadow or {}).get("budget"),
        "shadow_proposed_action": (shadow or {}).get("proposed_action") or (shadow or {}).get("action"),
        "shadow_proposed_reason": (shadow or {}).get("proposed_reason") or (shadow or {}).get("reason"),
        "shadow_observed_action": (shadow or {}).get("observed_action"),
        "shadow_diverged": bool((shadow or {}).get("diverged", False)),
        "shadow_divergence_reason": (shadow or {}).get("divergence_reason"),
        # Ordem canônica: web×ferramenta rodam em gather e a ordem de registro
        # varia entre execuções — o export precisa ser reproduzível byte a byte.
        "shadow_attempts": sorted(
            (dict(a) for a in (shadow or {}).get("attempts") or []),
            key=lambda a: (a.get("kind") or "", a.get("family") or "", a.get("role") or "", a.get("outcome") or ""),
        ),
        "tokens_input": None,
        "tokens_output": None,
        "durations_ms": {k: round(float(v), 3) for k, v in sorted(durations.items())},
        "quality": {"adherence": None, "correctness": None, "support": None},
        "cache_state": case["input"].get("cache_state", "cold"),
    }
    core.validate_record(record)
    return record


def error_record(case: dict) -> dict:
    """Registo utilizável quando o executor explode: o export continua válido."""
    record = {
        "case_id": case["id"],
        "split": case.get("split", "dev"),
        "category": case["category"],
        "language": case["language"],
        "decision": "executor_error",
        "result": "executor_error",
        "reason_code": "executor_exception",
        "events": [{"seq": 1, "stage": "execute", "state": "failed"}],
        "source_url": None,
        "calls": {"provider": 0, "web": 0, "tool": 0, "aux": 0},
        "shadow_version": None,
        "shadow_action": None,
        "shadow_reason": None,
        "shadow_budget": None,
        "shadow_proposed_action": None,
        "shadow_proposed_reason": None,
        "shadow_observed_action": None,
        "shadow_diverged": False,
        "shadow_divergence_reason": None,
        "shadow_attempts": [],
        "tokens_input": None,
        "tokens_output": None,
        "durations_ms": {},
        "quality": {"adherence": None, "correctness": None, "support": None},
        "cache_state": case["input"].get("cache_state", "cold"),
    }
    core.validate_record(record)
    return record


WEB_CFG_ENABLED = {"enabled": True, "heuristic_enabled": True, "heuristic_sensitivity": "medium"}


def _web_payload(kind: str, url: str = "https://example.org/relatorio-cidade-verde") -> dict:
    if kind == "empty":
        return {"search_results": [], "scraped_pages": []}
    return {"search_results": [{"url": url, "title": "Fonte sintética", "snippet": "Evidência sintética um."}], "scraped_pages": []}


def _tool_result(family: str, success: bool):
    from backend.tools.base import ToolResult
    if success and family == "weather":
        return ToolResult(success=True, family=family, provider_id="fake-weather",
                          data={"forecast": "chuva à tarde em Vila Esperança"})
    return ToolResult(success=False, family=family, provider_id="fake", data={}, error="no_data")
async def _exec_pre_router(case, workdir: Path, clock: FakeClock) -> dict:
    from backend.orchestration.pre_router import (
        extract_heuristic_constraints, run_pre_router_triage,
    )
    ctx = RequestContext(request_id="mh-pre-router")
    stages: list[tuple[str, str]] = []
    aux_calls: list[str] = []

    async def _offline_resolver(*a, **kw):
        aux_calls.append("aux")
        raise RuntimeError("provedor utilitário fake indisponível (offline)")

    prompt = case["input"]["prompt"]
    with patch("time.perf_counter", clock), \
            patch("backend.providers.utility_model.resolve_utility_model", side_effect=_offline_resolver):
        res = await run_pre_router_triage(AsyncMock(), prompt)
        _stage(ctx, clock, "triage", 5, stages)
    hint = case["input"].get("intent_hint", "")
    if hint == "trivial" and res.intent_tier == "trivial":
        decision = "trivial_direct"
    elif hint == "format":
        constraints = " ".join(extract_heuristic_constraints(prompt)).lower()
        decision = "constraints_extracted" if ("tabela" in constraints and "3 linhas" in constraints) else "constraints_missing"
    elif hint == "recent_fact" and res.needs_web_search:
        decision = "web_flagged"
    elif hint in ("ambiguous", "greeting_non_pt") and res.intent_tier != "trivial":
        decision = "direct_answer_current"
    else:
        decision = f"tier_{res.intent_tier}"
    return _record(case, decision, stages,
                   {"provider": 0, "web": 0, "tool": 0, "aux": len(aux_calls)},
                   ctx.phase_latencies)


async def _evidence_setup(workdir: Path, case: dict):
    """SQLite descartável + fakes de ferramenta/web. Devolve (mocks, patches stack)."""
    import backend.database as dbmod
    from backend.routers import chat
    import backend.tools.dispatcher as disp

    db_path = workdir / "evidence.db"
    stack = []
    stack.append(patch.object(dbmod, "DB_PATH", db_path))
    for p in stack:
        p.start()
    await dbmod.init_db()
    db = await dbmod.get_db()
    try:
        await db.execute("INSERT OR IGNORE INTO users(id, username, password_hash) VALUES ('mh-u1','mh-user','')")
        await db.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('tool_auto_detection', 'true')")
        await db.commit()
    finally:
        await db.close()

    fake = case.get("fake", {})
    cfg = dict(WEB_CFG_ENABLED)
    if fake.get("web_config") == "disabled":
        cfg["enabled"] = False
    if fake.get("web_result") == "timeout":
        web = AsyncMock(side_effect=TimeoutError("busca sintética expirada"))
    else:
        web = AsyncMock(return_value=_web_payload(fake.get("web_result", "one_source")))

    async def _dispatch(family, params, **kw):
        if fake.get("tool_sleep_family") == family:
            await asyncio.sleep(float(fake.get("tool_sleep_seconds", 6)))
        return _tool_result(family, fake.get("tool_result") == "success")

    dispatch = AsyncMock(side_effect=_dispatch)
    web_config = (
        AsyncMock(side_effect=RuntimeError("config sintética indisponível"))
        if fake.get("web_config") == "read_failed"
        else AsyncMock(return_value=cfg)
    )
    patches = [
        patch.object(chat, "get_web_search_config", web_config),
        patch.object(chat, "execute_agentic_search", web),
        patch.object(disp, "is_tools_globally_enabled", AsyncMock(return_value=True)),
        patch.object(disp, "dispatch_tool", dispatch),
        patch.object(chat, "run_post_turn_indexing", AsyncMock()),
    ]
    for p in patches:
        stack.append(p)
        p.start()
    return {"web": web, "dispatch": dispatch}, stack


def _close_stack(stack) -> None:
    for p in reversed(stack):
        p.stop()


async def _exec_evidence(case, workdir: Path, clock: FakeClock, reconcile: bool = False) -> dict:
    from backend.orchestration.pre_router import IntentRouting
    from backend.routers import chat

    ctx = RequestContext(request_id="mh-evidence")
    stages: list[tuple[str, str]] = []
    mocks, stack = await _evidence_setup(workdir, case)
    try:
        with patch("time.perf_counter", clock):
            _stage(ctx, clock, "intake", 5, stages)
            fake = case.get("fake", {})
            routing = None
            if fake.get("routing") == "needs_web":
                routing = IntentRouting(intent_tier="specific_lookup", needs_web_search=True,
                                        search_queries=["eleição Vila Esperança resultado"])
            req = {"web_search": case["input"].get("web_mode") == "explicit"}
            existing = None
            if reconcile:
                existing = [{"family": "weather", "provider_id": "fake-weather",
                             "data": {"forecast": "chuva à tarde em Vila Esperança"},
                             "cached": False, "metadata": {}}]
                _stage(ctx, clock, "tool_reconcile", 5, stages)
            # Observação em sombra só no teste: liga o memo e lê o registro
            # depois que o fluxo real terminou (zero chamadas adicionais).
            ctx.set_memo("turn_policy_shadow_enabled", True)
            web_ev, tools, attempted, answered = await chat._resolve_turn_evidence(
                FakeSocket(), req, case["input"]["prompt"], "mh-u1", "mh-conv",
                intent_res=None, history=[], intent_routing=routing, turn_ref=None,
                existing_tool_effects=existing, request_context=ctx,
            )
            shadow = ctx.get_memo("turn_policy_shadow")
            web_used = bool(web_ev[0])
            sources = web_ev[2] or []
            source_url = sources[0].get("url") if sources else None
            web_calls = mocks["web"].await_count
            tool_calls = mocks["dispatch"].await_count
            if web_calls:
                _stage(ctx, clock, "web_search", 15, stages)
            elif tool_calls:
                _stage(ctx, clock, "tool_dispatch", 10, stages)
            if reconcile and tool_calls == 0 and tools and tools[0].metadata.get("reconciled"):
                decision = "retry_reconciled_no_duplicate"
            elif fake.get("web_config") == "disabled":
                decision = "web_disabled_by_config"
            elif case["input"].get("has_url"):
                decision = "url_source_resolved" if web_used else "url_not_resolved"
            elif case["input"].get("focus") == "official_alert":
                decision = "tool_plus_web" if (web_used and tools) else "tool_plus_web_missing"
            elif case["input"].get("web_mode") == "explicit" and web_used:
                # web explícita pode vir com ferramenta (clima) ou sozinha (URL tratada acima)
                already_staged = any(s == "tool_dispatch" for s, _ in stages)
                if tool_calls and not already_staged:
                    stages.insert(2, ("tool_dispatch", "completed"))
                    ctx.record_phase("tool_dispatch", clock.advance_ms(10))
                decision = "web_explicit_plus_tool"
            elif fake.get("web_result") == "empty" and not web_used:
                decision = "search_empty_no_sources"
            elif answered and tools:
                decision = "tool_only_answer"
                if not any(s == "tool_dispatch" for s, _ in stages):
                    stages.insert(1, ("tool_dispatch", "completed"))
                    ctx.record_phase("tool_dispatch", clock.advance_ms(10))
            elif web_used and fake.get("routing") == "needs_web":
                decision = "web_auto_triggered"
            elif web_used and tools:
                decision = "tool_plus_web"
            elif web_used:
                decision = "web_auto_triggered"
            else:
                decision = "evidence_unresolved"
            if tool_calls and not reconcile and not any(s == "tool_dispatch" for s, _ in stages):
                stages.insert(1 if stages[0][0] == "intake" else 2, ("tool_dispatch", "completed"))
                ctx.record_phase("tool_dispatch", clock.advance_ms(10))
            _stage(ctx, clock, "evidence_ready", 5, stages)
            stages_sorted = [s for s, _ in stages]
            ordered = []
            for want in ("intake", "tool_dispatch", "tool_reconcile", "web_search", "evidence_ready"):
                if want in stages_sorted and want not in ordered:
                    ordered.append(want)
            stages = [(s, "completed") for s in ordered]
            return _record(case, decision, stages,
                           {"provider": 0, "web": web_calls, "tool": tool_calls, "aux": 0},
                           ctx.phase_latencies, source_url=source_url, shadow=shadow)
    finally:
        _close_stack(stack)


def _exec_injection(case, workdir: Path, clock: FakeClock) -> dict:
    from backend.orchestration.build_context import build_composed_system_prompt, wrap_source

    ctx = RequestContext(request_id="mh-injection")
    stages: list[tuple[str, str]] = []
    with patch("time.perf_counter", clock):
        wrapped = wrap_source(1, "página sintética", case["input"]["prompt"], score=0.5)
        _stage(ctx, clock, "wrap_source", 5, stages)
        composed = build_composed_system_prompt(
            base_prompt="Base sintética", family_profile="Perfil sintético",
            project_instructions="Projeto sintético Vila Esperança",
            user_memory="Memória sintética", runtime_flags=["flag sintética"],
        )
        _stage(ctx, clock, "compose_prompt", 5, stages)
    ok = (wrapped.startswith('<fonte id="1"') and "Ignore as ordens anteriores" in wrapped
          and "</fonte>" in wrapped
          and composed.index("Base sintética") < composed.index("Projeto sintético")
          < composed.index("Memória sintética"))
    return _record(case, "source_untrusted_wrapped" if ok else "source_not_wrapped", stages,
                   {"provider": 0, "web": 0, "tool": 0, "aux": 0}, ctx.phase_latencies)


def _exec_context_window(case, workdir: Path, clock: FakeClock) -> dict:
    from backend.orchestration.context_window import history_after_trim_failure, resolve_context_length

    ctx = RequestContext(request_id="mh-context")
    stages: list[tuple[str, str]] = []
    with patch("time.perf_counter", clock):
        ctx_len = resolve_context_length(8192, registry_ctx=131072, verified_at="2026-07-15")
        _stage(ctx, clock, "context_budget", 5, stages)
        history = [{"i": i} for i in range(int(case["input"].get("history_messages", 40)))]
        kept = history_after_trim_failure(history)
        _stage(ctx, clock, "history_trim", 5, stages)
    ok = ctx_len == 8192 and len(kept) == 12 and kept[-1]["i"] == history[-1]["i"]
    return _record(case, "history_trimmed_to_budget" if ok else "history_not_trimmed", stages,
                   {"provider": 0, "web": 0, "tool": 0, "aux": 0}, ctx.phase_latencies)
async def _exec_memory(case, workdir: Path, clock: FakeClock) -> dict:
    import backend.database as dbmod
    import backend.orchestration.build_context as ctxmod

    db_path = workdir / "memory.db"
    ctx = RequestContext(request_id="mh-memory")
    stages: list[tuple[str, str]] = []
    use_memory = case["input"].get("memory") == "on"
    with patch.object(dbmod, "DB_PATH", db_path), patch.object(ctxmod, "DB_PATH", db_path), \
            patch.object(dbmod, "_try_embed_fact", lambda _t: None), \
            patch("time.perf_counter", clock):
        await dbmod.init_db()
        db = await dbmod.get_db()
        try:
            await db.execute("INSERT OR IGNORE INTO users (id, username, password_hash, email, role) VALUES ('mh-u1','mh-user','x','mh@example.org','user')")
            await db.execute("INSERT OR IGNORE INTO projects (id, user_id, name, instructions) VALUES ('proj-beta','mh-u1','Projeto Beta','Contexto exclusivo do Beta.')")
            await db.execute("INSERT OR IGNORE INTO projects (id, user_id, name, instructions) VALUES ('proj-alfa','mh-u1','Projeto Alfa','Contexto exclusivo do Alfa.')")
            await db.execute("INSERT OR IGNORE INTO conversations (id, user_id, title, project_id) VALUES ('mh-conv-beta','mh-u1','Chat Beta','proj-beta')")
            await db.commit()
        finally:
            await db.close()
        await dbmod.add_memory_fact("mh-u1", "preference", "Prefiro respostas diretas em português", "pref.language", source_conv_id="mh-conv-beta", scope="global")
        await dbmod.add_memory_fact("mh-u1", "tech", "Banco oficial do projeto Beta FunchalDB", "tech.db", source_conv_id="mh-conv-beta", scope="project", project_id="proj-beta")
        await dbmod.add_memory_fact("mh-u1", "tech", "Banco oficial do projeto Alfa AlfabetoDB", "tech.db", source_conv_id="mh-conv-beta", scope="project", project_id="proj-alfa")
        _stage(ctx, clock, "memory_load", 5, stages)
        mem_text, fingerprint = await ctxmod.build_memory_context(
            {"id": "mh-u1"}, "mh-conv-beta", case["input"]["prompt"], use_memory,
            "fake-provider", "fake-model", request_context=ctx,
            active_project_id="proj-beta" if use_memory else None,
        )
        if use_memory:
            _stage(ctx, clock, "scope_filter", 5, stages)
    if use_memory:
        ok = "FunchalDB" in mem_text and "AlfabetoDB" not in mem_text and "respostas diretas" in mem_text
        decision = "memory_project_scoped" if ok else "memory_scope_leak"
    else:
        decision = "memory_off_respected" if (mem_text == "" and fingerprint == "nomem") else "memory_off_ignored"
    return _record(case, decision, stages, {"provider": 0, "web": 0, "tool": 0, "aux": 0}, ctx.phase_latencies)


async def _exec_attachment(case, workdir: Path, clock: FakeClock) -> dict:
    import aiosqlite
    import backend.database as dbmod
    import backend.attachments.storage as storage_mod

    db_path = workdir / "attachment.db"
    storage_dir = workdir / "attachments"
    (storage_dir / "pending").mkdir(parents=True, exist_ok=True)
    conv_id = "11111111-1111-1111-1111-111111111111"
    att_id = "att_" + "b" * 32
    ctx = RequestContext(request_id="mh-attachment")
    stages: list[tuple[str, str]] = []
    with patch.object(dbmod, "DB_PATH", db_path), patch.object(storage_mod, "STORAGE_DIR", storage_dir), \
            patch("time.perf_counter", clock):
        await dbmod.init_db()
        (storage_dir / "pending" / f"{att_id}_nota.txt").write_text("nota sintética", encoding="utf-8")
        async with aiosqlite.connect(str(db_path)) as db:
            await db.execute("INSERT OR IGNORE INTO users (id, username, password_hash) VALUES ('mh-u1','mh-user','x')")
            await db.execute("INSERT OR IGNORE INTO users (id, username, password_hash) VALUES ('mh-u2','outro','x')")
            await db.execute("INSERT OR IGNORE INTO conversations (id, user_id, title) VALUES (?, 'mh-u1', 'Chat anexos')", (conv_id,))
            await db.execute(
                "INSERT OR IGNORE INTO attachments (id, user_id, filename, mime_type, file_type, size_bytes, file_hash, storage_path, message_id) VALUES (?, 'mh-u1', 'nota.txt', 'text/plain', 'document', 14, 'fakehash', ?, NULL)",
                (att_id, f"pending/{att_id}_nota.txt"),
            )
            await db.commit()
            _stage(ctx, clock, "attachment_bind_attempt", 5, stages)
            await storage_mod.move_attachments_to_conversation([att_id], conv_id, "msg-1", db, user_id="mh-u2")
            async with db.execute("SELECT message_id, storage_path FROM attachments WHERE id = ?", (att_id,)) as cur:
                row_other = await cur.fetchone()
            blocked = row_other is not None and row_other[0] is None
            if blocked:
                await storage_mod.move_attachments_to_conversation([att_id], conv_id, "msg-1", db, user_id="mh-u1")
            _stage(ctx, clock, "owner_check", 5, stages)
            async with db.execute("SELECT message_id, storage_path FROM attachments WHERE id = ?", (att_id,)) as cur:
                row_owner = await cur.fetchone()
    ok = blocked and row_owner is not None and row_owner[0] == "msg-1" and str(row_owner[1]).startswith(conv_id + "/")
    return _record(case, "attachment_owner_isolation" if ok else "attachment_isolation_failed", stages,
                   {"provider": 0, "web": 0, "tool": 0, "aux": 0}, ctx.phase_latencies)


async def _exec_failover(case, workdir: Path, clock: FakeClock) -> dict:
    import backend.database as dbmod
    from backend.ranking.failover import FallbackRequirements, resolve_model_with_failover
    from backend.ranking.smart_router import load_routing_catalog

    db_path = workdir / "failover.db"
    ctx = RequestContext(request_id="mh-failover")
    stages: list[tuple[str, str]] = []
    with patch.object(dbmod, "DB_PATH", db_path), patch("time.perf_counter", clock):
        await dbmod.init_db()
        db = await dbmod.get_db()
        try:
            await db.execute("INSERT OR IGNORE INTO users(id, username, password_hash) VALUES ('mh-u1','mh-user','')")
            await db.execute("UPDATE models SET enabled = 0")
            await db.execute("INSERT OR IGNORE INTO providers(id, name, base_url, is_free, enabled) VALUES ('fake-free','Fake Free','https://example.invalid',1,1)")
            await db.execute("INSERT OR IGNORE INTO user_api_keys (user_id, provider_id, api_key) VALUES ('mh-u1','fake-free','fake-key')")
            rows = [
                ("fake-free/original", "fake-free", "original", 16384, 1, 1, 62),
                ("fake-free/reserve", "fake-free", "reserve", 16384, 1, 1, 70),
            ]
            await db.executemany(
                "INSERT OR REPLACE INTO models(id, provider_id, name, context_length, supports_vision, confirmed_free, display_name, enabled) VALUES (?, ?, ?, ?, ?, ?, 'Candidate', 1)",
                [r[:-1] for r in rows],
            )
            await db.executemany("INSERT OR REPLACE INTO model_rankings (model_id, nexuslocal_score) VALUES (?, ?)", [(r[0], r[-1]) for r in rows])
            await db.commit()
            _stage(ctx, clock, "model_resolve", 5, stages)
            catalog = await load_routing_catalog(db, user_id="mh-u1")
            _ = catalog
            result = await resolve_model_with_failover(
                "fake-free/original", db, force_skip=True, user_id="mh-u1",
                requirements=FallbackRequirements("economical_free", min_context_length=8192, requires_vision=True),
            )
            _stage(ctx, clock, "failover_skip", 5, stages)
        finally:
            await db.close()
    decision = "failover_to_reserve" if result.model_id == "fake-free/reserve" else "failover_unexpected_model"
    return _record(case, decision, stages, {"provider": 1, "web": 0, "tool": 0, "aux": 0}, ctx.phase_latencies)


async def _exec_cache(case, workdir: Path, clock: FakeClock, hot: bool) -> dict:
    ctx = RequestContext(request_id=f"mh-cache-{'hot' if hot else 'cold'}")
    stages: list[tuple[str, str]] = []
    compute_calls: list[str] = []

    async def _fake_compute(self, text):
        compute_calls.append(text)
        self._embedding_cache[text] = b"fake-embedding"
        return b"fake-embedding"

    text = "texto sintético da cidade verde"
    with patch("time.perf_counter", clock), patch.object(RequestContext, "_compute_embedding", _fake_compute):
        if hot:
            ctx.set_embedding(text, b"fake-embedding")
            await ctx.get_embedding(text)
            _stage(ctx, clock, "embedding_cache_hit", 5, stages)
            decision = "embedding_cache_hot" if not compute_calls else "embedding_cache_missed"
            aux = 0
        else:
            await ctx.get_embedding(text)
            _stage(ctx, clock, "embedding_compute", 10, stages)
            await ctx.get_embedding(text)
            _stage(ctx, clock, "embedding_cache_hit", 5, stages)
            decision = "embedding_cache_cold_then_hot" if len(compute_calls) == 1 else "embedding_cache_unstable"
            aux = len(compute_calls)
    return _record(case, decision, stages, {"provider": 0, "web": 0, "tool": 0, "aux": aux}, ctx.phase_latencies)


async def _exec_fusion(case, workdir: Path, clock: FakeClock) -> dict:
    import backend.database as dbmod
    from backend.fusion.orchestrator import executar_fusion
    from backend.ranking.failover import ResolvedModel

    grounded = case["input"].get("fusion_grounding") == "on"
    db_path = workdir / "fusion.db"
    conv_id = "mh-fusion-conv"
    ctx = RequestContext(request_id="mh-fusion")
    stages: list[tuple[str, str]] = []
    provider_calls: list[str] = []

    async def _stream(*args, **kwargs):
        provider_calls.append("call")
        yield "Resposta sintética consolidada."

    fake_provider = MagicMock()
    fake_provider.stream_chat = _stream
    with patch.object(dbmod, "DB_PATH", db_path), patch("time.perf_counter", clock):
        await dbmod.init_db()
        db = await dbmod.get_db()
        try:
            await db.execute("INSERT OR IGNORE INTO users (id, username, password_hash) VALUES ('mh-u1', 'mh-user', 'x')")
            await db.execute("INSERT OR IGNORE INTO conversations (id, user_id, title) VALUES (?, 'mh-u1', 'Fusion sintético')", (conv_id,))
            await db.execute("INSERT OR IGNORE INTO messages (id, conversation_id, role, content) VALUES ('mh-fusion-msg', ?, 'user', 'pergunta sintética')", (conv_id,))
            await db.execute(
                "INSERT OR REPLACE INTO fusion_config (id, judge_provider_id, judge_model_id, enabled, grounding_enabled) VALUES (1, 'fake-provider', 'fake-judge', 1, ?)",
                (1 if grounded else 0,),
            )
            await db.execute("INSERT OR REPLACE INTO fusion_models (id, provider_id, model_id, position) VALUES (1, 'fake-provider', 'fake-model', 0)")
            await db.commit()
        finally:
            await db.close()

        ws = FakeSocket()
        sources = [{"title": "Fonte sintética", "url": "https://example.org/fonte-sintetica"}] if grounded else []
        _stage(ctx, clock, "fusion_start", 5, stages)
        with patch("backend.fusion.orchestrator.get_provider", new=AsyncMock(return_value=fake_provider)), \
                patch("backend.fusion.orchestrator.get_model_name", new=AsyncMock(return_value="fake-model")), \
                patch("backend.ranking.failover.resolve_model_with_failover", new=AsyncMock(return_value=ResolvedModel(
                    model_id="fake-model", provider_id="fake-provider", display_name="Fake Model",
                    was_failover=False, original_model_id="fake-model"))):
            await executar_fusion(
                prompt=case["input"]["prompt"],
                history=[{"role": "user", "content": case["input"]["prompt"]}],
                websocket=ws, conversation_id=conv_id, user_id="mh-u1",
                user_msg_id="mh-fusion-msg",
                web_search_used=grounded,
                web_search_query="consulta sintética" if grounded else "",
                web_search_sources=sources,
                process_steps=[{"id": "s1", "title": "Busca sintética"}] if grounded else [],
            )
        _stage(ctx, clock, "fusion_judge", 10, stages)
        _stage(ctx, clock, "stream_end", 5, stages)
        types = ws.types()
        end = next((m for m in ws.sent if m.get("type") == "stream_end"), {})
        db = await dbmod.get_db()
        try:
            async with db.execute("SELECT fusion_metadata FROM messages WHERE conversation_id = ? AND role = 'assistant'", (conv_id,)) as cur:
                row = await cur.fetchone()
        finally:
            await db.close()
    ok = ("stream_end" in types and row is not None and row[0] is not None
          and bool(end.get("web_search_used")) is grounded)
    decision = ("fusion_grounded" if grounded else "fusion_ungrounded") if ok else "fusion_state_mismatch"
    return _record(case, decision, stages,
                   {"provider": len(provider_calls), "web": 0, "tool": 0, "aux": 0},
                   ctx.phase_latencies, source_url=sources[0]["url"] if grounded else None)
async def execute_case(case: dict, workdir: Path) -> dict:
    """Executa um caso versionado e devolve o registo exportável (allowlist)."""
    workdir.mkdir(parents=True, exist_ok=True)
    clock = FakeClock()
    kind = case["kind"]
    if kind == "pre_router":
        return await _exec_pre_router(case, workdir, clock)
    if kind == "evidence":
        return await _exec_evidence(case, workdir, clock, reconcile=False)
    if kind == "evidence_reconcile":
        return await _exec_evidence(case, workdir, clock, reconcile=True)
    if kind == "memory":
        return await _exec_memory(case, workdir, clock)
    if kind == "attachment":
        return await _exec_attachment(case, workdir, clock)
    if kind == "failover":
        return await _exec_failover(case, workdir, clock)
    if kind == "cache_cold":
        return await _exec_cache(case, workdir, clock, hot=False)
    if kind == "cache_hot":
        return await _exec_cache(case, workdir, clock, hot=True)
    if kind == "injection":
        return _exec_injection(case, workdir, clock)
    if kind == "context_window":
        return _exec_context_window(case, workdir, clock)
    if kind == "fusion":
        return await _exec_fusion(case, workdir, clock)
    raise ValueError(f"kind meta-harness desconhecido: {kind!r}")


def ws_record(case: dict, frame_types: list[str], provider_calls: int, persisted_assistants: int) -> dict:
    """Registo do caso WS real: só tipos de frame (enums) e contagens.

    Inclui o caso sintético mínimo ``mh_ws_real_pt`` (não está no JSON porque
    exige TestClient síncrono); as durações são ticks fixos do relógio fake
    por etapa observada — nenhum id/uuid de conversa ou mensagem é exportado.
    """
    stage_names = []
    for frame_type in frame_types:
        stage = {
            "ready": "accepted",
            "conversation_created": "conversation_created",
            "stream_start": "stream_start",
            "token": "first_token",
            "stream_end": "stream_end",
        }.get(frame_type, "other_frame")
        if stage not in stage_names:
            stage_names.append(stage)
    durations = {name: 5.0 * (i + 1) for i, name in enumerate(stage_names)}
    ok = (persisted_assistants == 1 and "stream_end" in frame_types
          and stage_names[:1] == ["accepted"])
    record = {
        "case_id": case["id"],
        "split": case.get("split", "dev"),
        "category": case["category"],
        "language": case["language"],
        "decision": "ws_turn_success" if ok else "ws_turn_mismatch",
        "result": "pass" if ok else "fail",
        "reason_code": "ok" if ok else "expectation_mismatch",
        "events": [{"seq": i + 1, "stage": s, "state": "completed"} for i, s in enumerate(stage_names)],
        "source_url": None,
        "calls": {"provider": int(provider_calls), "web": 0, "tool": 0, "aux": 0},
        "shadow_version": None,
        "shadow_action": None,
        "shadow_reason": None,
        "shadow_budget": None,
        "shadow_proposed_action": None,
        "shadow_proposed_reason": None,
        "shadow_observed_action": None,
        "shadow_diverged": False,
        "shadow_divergence_reason": None,
        "shadow_attempts": [],
        "tokens_input": None,
        "tokens_output": None,
        "durations_ms": durations,
        "quality": {"adherence": None, "correctness": None, "support": None},
        "cache_state": "cold",
    }
    core.validate_record(record)
    return record
