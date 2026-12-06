"""Instrumentação e agregação de métricas do Modo Fusion (F-01 / Seção 5).

Registra exclusivamente identificadores opacos, papéis, provedores, contagens,
tempos monotônicos e motivos categorizados. Nunca registra prompts, respostas,
URLs, material de memória ou credenciais.
"""

from __future__ import annotations

import contextlib
import contextvars
from dataclasses import dataclass, field
import json
import math
import re
import statistics
import time
from typing import Any, Callable, Iterable, Iterator, Optional

from backend.logging_config import get_logger

logger = get_logger(__name__)

_METRICS_SINK: contextvars.ContextVar[Optional[Callable[["FusionTurnMetrics"], None]]] = (
    contextvars.ContextVar("fusion_metrics_sink", default=None)
)
_CURRENT_FUSION_METRICS: contextvars.ContextVar[Optional["FusionTurnMetrics"]] = (
    contextvars.ContextVar("current_fusion_metrics", default=None)
)

_REASONING_BLOCK_RE = re.compile(
    r"<(think|thinking|reasoning|analysis)\b[^>]*>[\s\S]*?</\1>",
    re.IGNORECASE,
)
_OPEN_REASONING_RE = re.compile(
    r"<(think|thinking|reasoning|analysis)\b[^>]*>[\s\S]*$",
    re.IGNORECASE,
)
_PARTIAL_TAG_PREFIXES = ("<think", "<thinking", "<reasoning", "<analysis")


def has_visible_public_text(accumulated: str) -> bool:
    """Retorna True somente quando há texto público não vazio fora de tags de raciocínio."""
    if not accumulated:
        return False
    stripped = _REASONING_BLOCK_RE.sub("", accumulated)
    stripped = _OPEN_REASONING_RE.sub("", stripped).strip()
    if not stripped:
        return False
    low = stripped.lower()
    if low.startswith("<") and ">" not in low and any(p.startswith(low) for p in _PARTIAL_TAG_PREFIXES):
        return False
    return True


def get_current_fusion_metrics() -> Optional["FusionTurnMetrics"]:
    return _CURRENT_FUSION_METRICS.get()


def set_current_fusion_metrics(metrics: Optional["FusionTurnMetrics"]) -> contextvars.Token:
    return _CURRENT_FUSION_METRICS.set(metrics)


def reset_current_fusion_metrics(token: contextvars.Token) -> None:
    _CURRENT_FUSION_METRICS.reset(token)


@contextlib.contextmanager
def capture_fusion_metrics() -> Iterator[list["FusionTurnMetrics"]]:
    """Context manager para capturar ``FusionTurnMetrics`` emitidos no escopo atual."""
    captured: list[FusionTurnMetrics] = []
    token = _METRICS_SINK.set(captured.append)
    try:
        yield captured
    finally:
        _METRICS_SINK.reset(token)


def percentile(values: list[float], p: float) -> Optional[float]:
    """Calcula percentil linear determinístico (0 <= p <= 100) via biblioteca padrão."""
    if not values:
        return None
    ordered = sorted(float(v) for v in values)
    if len(ordered) == 1:
        return round(ordered[0], 3)
    k = (len(ordered) - 1) * (p / 100.0)
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return round(ordered[int(k)], 3)
    d0 = ordered[f] * (c - k)
    d1 = ordered[c] * (k - f)
    return round(d0 + d1, 3)


@dataclass
class FusionAttemptMetric:
    role: str  # "refine" | "proposer" | "claim_detector" | "judge"
    logical_attempt: int
    original_model_id: str
    effective_model_id: str
    provider_id: str
    position: Optional[int] = None
    was_failover: bool = False
    dispatched_to_provider: bool = True
    dispatch_ms: Optional[float] = None
    first_chunk_ms: Optional[float] = None
    end_ms: Optional[float] = None
    duration_ms: Optional[float] = None
    outcome: str = "pending"  # success | error | timeout | cancelled | rejected_local | empty
    reason: Optional[str] = None
    http_status: Optional[int] = None
    http_attempts: Optional[int] = None
    http_count_coverage: str = "logical_only"
    started_mono: float = field(default_factory=time.perf_counter, repr=False)

    def to_log_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "position": self.position,
            "logical_attempt": self.logical_attempt,
            "original_model_id": self.original_model_id,
            "effective_model_id": self.effective_model_id,
            "provider_id": self.provider_id,
            "was_failover": self.was_failover,
            "dispatched_to_provider": self.dispatched_to_provider,
            "dispatch_ms": round(self.dispatch_ms, 3) if self.dispatch_ms is not None else None,
            "first_chunk_ms": round(self.first_chunk_ms, 3) if self.first_chunk_ms is not None else None,
            "end_ms": round(self.end_ms, 3) if self.end_ms is not None else None,
            "duration_ms": round(self.duration_ms, 3) if self.duration_ms is not None else None,
            "outcome": self.outcome,
            "reason": self.reason,
            "http_status": self.http_status,
            "http_attempts": self.http_attempts,
            "http_count_coverage": self.http_count_coverage,
        }


@dataclass
class FusionTurnMetrics:
    turn_opaque_id: str
    conversation_opaque_id: str
    accepted_mono: float
    fusion_entered_mono: float
    request_opaque_id: Optional[str] = None

    phases: dict[str, dict[str, float]] = field(default_factory=dict)
    attempts: list[FusionAttemptMetric] = field(default_factory=list)

    planned_positions: int = 0
    dispatched_positions: int = 0
    valid_positions: int = 0
    rejected_positions: int = 0
    panel_started: bool = False

    judge_model_id: Optional[str] = None
    judge_provider_id: Optional[str] = None
    judge_start_ms: Optional[float] = None
    judge_first_raw_chunk_ms: Optional[float] = None
    judge_first_public_text_ms: Optional[float] = None
    judge_first_delivered_text_ms: Optional[float] = None

    grounding_enabled: bool = False
    grounding_queries_count: int = 0
    grounding_searches_count: int = 0
    grounding_found: Optional[bool] = None
    grounding_duration_ms: Optional[float] = None

    t2_quorum_ms: Optional[float] = None
    t3_panel_done_ms: Optional[float] = None
    third_added_value: Optional[bool] = None

    server_completed_ms: Optional[float] = None
    terminal_ms: Optional[float] = None
    terminal_delivered_ms: Optional[float] = None
    terminal_count: int = 0
    terminal_outcome: Optional[str] = None
    terminal_reason: Optional[str] = None
    cache_hit: bool = False
    shortcut_used: Optional[str] = None
    client_detached_during_judge: bool = False
    client_detached_at_terminal: bool = False

    _phase_starts: dict[str, float] = field(default_factory=dict, repr=False)
    _finalized: bool = field(default=False, repr=False)

    def rel_ms(self, now: Optional[float] = None) -> float:
        t = time.perf_counter() if now is None else now
        return max(0.0, (t - self.accepted_mono) * 1000.0)

    def start_phase(self, name: str) -> float:
        now = time.perf_counter()
        self._phase_starts[name] = now
        entry = self.phases.setdefault(name, {})
        entry["start_ms"] = round(self.rel_ms(now), 3)
        self._log_event("phase_start", {"phase": name, "t_ms": entry["start_ms"]})
        return now

    def end_phase(self, name: str) -> Optional[float]:
        now = time.perf_counter()
        end_ms = round(self.rel_ms(now), 3)
        entry = self.phases.setdefault(name, {})
        entry["end_ms"] = end_ms
        start_mono = self._phase_starts.get(name)
        if start_mono is not None:
            entry["duration_ms"] = round(max(0.0, (now - start_mono) * 1000.0), 3)
        self._log_event(
            "phase_end",
            {"phase": name, "t_ms": end_ms, "duration_ms": entry.get("duration_ms")},
        )
        return entry.get("duration_ms")

    def start_attempt(
        self,
        *,
        role: str,
        logical_attempt: int,
        original_model_id: str,
        effective_model_id: str,
        provider_id: str,
        position: Optional[int] = None,
        was_failover: bool = False,
        dispatched_to_provider: bool = True,
    ) -> FusionAttemptMetric:
        now = time.perf_counter()
        attempt = FusionAttemptMetric(
            role=role,
            position=position,
            logical_attempt=logical_attempt,
            original_model_id=original_model_id,
            effective_model_id=effective_model_id,
            provider_id=provider_id,
            was_failover=was_failover,
            dispatched_to_provider=dispatched_to_provider,
            dispatch_ms=self.rel_ms(now) if dispatched_to_provider else None,
            started_mono=now,
        )
        self.attempts.append(attempt)
        self._log_event("attempt_dispatch", attempt.to_log_dict())
        return attempt

    def mark_attempt_first_chunk(self, attempt: FusionAttemptMetric) -> None:
        if attempt.first_chunk_ms is None:
            attempt.first_chunk_ms = self.rel_ms()

    def finish_attempt(
        self,
        attempt: FusionAttemptMetric,
        *,
        outcome: str,
        reason: Optional[str] = None,
        http_status: Optional[int] = None,
        provider: Any = None,
    ) -> None:
        now = time.perf_counter()
        attempt.end_ms = self.rel_ms(now)
        attempt.duration_ms = max(0.0, (now - attempt.started_mono) * 1000.0)
        attempt.outcome = outcome
        attempt.reason = reason
        attempt.http_status = http_status
        http_attempts = getattr(provider, "last_http_attempts", None)
        if isinstance(http_attempts, int) and http_attempts >= 0:
            attempt.http_attempts = http_attempts
            attempt.http_count_coverage = "transport_instrumented"
        elif attempt.dispatched_to_provider:
            attempt.http_attempts = 1
            attempt.http_count_coverage = "logical_only"
        else:
            attempt.http_attempts = 0
            attempt.http_count_coverage = "local_skip"
        self._log_event("attempt_end", attempt.to_log_dict())

    def mark_judge_start(self, model_id: str, provider_id: str) -> None:
        self.judge_model_id = model_id
        self.judge_provider_id = provider_id
        if self.judge_start_ms is None:
            self.judge_start_ms = self.rel_ms()

    def mark_judge_public_text(self, delivered: bool) -> None:
        now = time.perf_counter()
        rel = self.rel_ms(now)
        if self.judge_first_public_text_ms is None:
            self.judge_first_public_text_ms = rel
        if delivered and self.judge_first_delivered_text_ms is None:
            self.judge_first_delivered_text_ms = rel
        elif not delivered:
            self.client_detached_during_judge = True

    def mark_judge_raw_chunk(self) -> None:
        if self.judge_first_raw_chunk_ms is None:
            self.judge_first_raw_chunk_ms = self.rel_ms()

    def mark_server_completed(self) -> None:
        if self.server_completed_ms is None:
            self.server_completed_ms = self.rel_ms()

    def mark_terminal(self, *, outcome: str, reason: str, delivered: bool) -> None:
        rel = self.rel_ms()
        self.terminal_count += 1
        self.terminal_ms = rel
        self.terminal_outcome = outcome
        self.terminal_reason = reason
        if delivered:
            self.terminal_delivered_ms = rel
        else:
            self.client_detached_at_terminal = True

    def logical_dispatch_count(self) -> int:
        return sum(1 for a in self.attempts if a.dispatched_to_provider)

    def http_dispatch_count(self) -> tuple[int, str]:
        dispatched = [a for a in self.attempts if a.dispatched_to_provider]
        if not dispatched:
            return 0, "none"
        total = sum(a.http_attempts or 1 for a in dispatched)
        all_instrumented = all(a.http_count_coverage == "transport_instrumented" for a in dispatched)
        any_instrumented = any(a.http_count_coverage == "transport_instrumented" for a in dispatched)
        coverage = (
            "transport_instrumented"
            if all_instrumented
            else ("partial_transport" if any_instrumented else "logical_only")
        )
        return total, coverage

    def to_summary_dict(self) -> dict[str, Any]:
        http_total, http_cov = self.http_dispatch_count()
        prep_ms = max(0.0, (self.fusion_entered_mono - self.accepted_mono) * 1000.0)
        return {
            "turn_id": self.turn_opaque_id,
            "request_id": self.request_opaque_id,
            "conversation_id": self.conversation_opaque_id,
            "prep_before_fusion_ms": round(prep_ms, 3),
            "planned_positions": self.planned_positions,
            "dispatched_positions": self.dispatched_positions,
            "valid_positions": self.valid_positions,
            "rejected_positions": self.rejected_positions,
            "panel_started": self.panel_started,
            "partial_failure": bool(
                self.panel_started and 0 < self.valid_positions < self.planned_positions
            ),
            "logical_dispatches": self.logical_dispatch_count(),
            "http_dispatches": http_total,
            "http_count_coverage": http_cov,
            "judge_model_id": self.judge_model_id,
            "judge_provider_id": self.judge_provider_id,
            "judge_start_ms": round(self.judge_start_ms, 3) if self.judge_start_ms is not None else None,
            "judge_first_raw_chunk_ms": (
                round(self.judge_first_raw_chunk_ms, 3)
                if self.judge_first_raw_chunk_ms is not None
                else None
            ),
            "judge_first_public_text_ms": (
                round(self.judge_first_public_text_ms, 3)
                if self.judge_first_public_text_ms is not None
                else None
            ),
            "judge_first_delivered_text_ms": (
                round(self.judge_first_delivered_text_ms, 3)
                if self.judge_first_delivered_text_ms is not None
                else None
            ),
            "server_completed_ms": (
                round(self.server_completed_ms, 3)
                if self.server_completed_ms is not None
                else None
            ),
            "terminal_ms": round(self.terminal_ms, 3) if self.terminal_ms is not None else None,
            "terminal_delivered_ms": (
                round(self.terminal_delivered_ms, 3)
                if self.terminal_delivered_ms is not None
                else None
            ),
            "terminal_count": self.terminal_count,
            "terminal_outcome": self.terminal_outcome,
            "terminal_reason": self.terminal_reason,
            "grounding_enabled": self.grounding_enabled,
            "grounding_queries_count": self.grounding_queries_count,
            "grounding_searches_count": self.grounding_searches_count,
            "grounding_found": self.grounding_found,
            "grounding_duration_ms": (
                round(self.grounding_duration_ms, 3)
                if self.grounding_duration_ms is not None
                else None
            ),
            "t2_quorum_ms": round(self.t2_quorum_ms, 3) if self.t2_quorum_ms is not None else None,
            "t3_panel_done_ms": (
                round(self.t3_panel_done_ms, 3) if self.t3_panel_done_ms is not None else None
            ),
            "third_added_value": self.third_added_value,
            "cache_hit": self.cache_hit,
            "shortcut_used": self.shortcut_used,
            "client_detached_during_judge": self.client_detached_during_judge,
            "client_detached_at_terminal": self.client_detached_at_terminal,
            "phases": self.phases,
            "attempts": [a.to_log_dict() for a in self.attempts],
        }

    def _log_event(self, event_name: str, payload: dict[str, Any]) -> None:
        safe_payload = {
            "event": f"fusion_{event_name}",
            "turn_id": self.turn_opaque_id,
            "conversation_id": self.conversation_opaque_id,
            **payload,
        }
        logger.info("fusion_metric %s", json.dumps(safe_payload, ensure_ascii=False, sort_keys=True))

    def finalize(self) -> dict[str, Any]:
        if self._finalized:
            return self.to_summary_dict()
        self._finalized = True
        summary = self.to_summary_dict()
        logger.info("fusion_turn_summary %s", json.dumps(summary, ensure_ascii=False, sort_keys=True))
        sink = _METRICS_SINK.get()
        if sink is not None:
            try:
                sink(self)
            except Exception:
                logger.debug("fusion metrics sink failed", exc_info=True)
        return summary


def aggregate_metrics(records: Iterable[FusionTurnMetrics | dict[str, Any]]) -> dict[str, Any]:
    """Agrega uma lista de métricas de turnos Fusion segundo a Seção 5 do plano."""
    summaries = [r.to_summary_dict() if isinstance(r, FusionTurnMetrics) else dict(r) for r in records]
    n = len(summaries)
    if n == 0:
        return {"turns": 0}

    first_public = [s["judge_first_public_text_ms"] for s in summaries if s.get("judge_first_public_text_ms") is not None]
    first_delivered = [s["judge_first_delivered_text_ms"] for s in summaries if s.get("judge_first_delivered_text_ms") is not None]
    total_all = [s["terminal_ms"] for s in summaries if s.get("terminal_ms") is not None]
    total_success = [
        s["terminal_ms"] for s in summaries
        if s.get("terminal_ms") is not None and s.get("terminal_outcome") == "success"
    ]
    total_partial_timeout = [
        s["terminal_ms"] for s in summaries
        if s.get("terminal_ms") is not None and s.get("terminal_reason") == "judge_partial_timeout"
    ]
    total_error = [
        s["terminal_ms"] for s in summaries
        if s.get("terminal_ms") is not None and s.get("terminal_outcome") not in ("success", None)
        and s.get("terminal_reason") != "judge_partial_timeout"
    ]

    logical_dispatches = [int(s.get("logical_dispatches", 0)) for s in summaries]
    http_dispatches = [int(s.get("http_dispatches", 0)) for s in summaries]
    panel_turns = [s for s in summaries if s.get("panel_started")]
    partial_failures = [s for s in panel_turns if s.get("partial_failure")]
    zero_proposals = [s for s in panel_turns if s.get("valid_positions", 0) == 0]

    by_role: dict[str, dict[str, int]] = {}
    by_outcome: dict[str, int] = {}
    by_http_status: dict[str, int] = {}
    fallback_count = 0
    retry_count = 0
    rate_limit_count = 0

    for s in summaries:
        out = s.get("terminal_outcome") or "unknown"
        by_outcome[out] = by_outcome.get(out, 0) + 1
        for a in s.get("attempts", []):
            role = a.get("role", "unknown")
            role_bucket = by_role.setdefault(role, {"logical": 0, "success": 0, "failed": 0, "rejected_local": 0})
            if a.get("dispatched_to_provider"):
                role_bucket["logical"] += 1
            if a.get("outcome") == "success":
                role_bucket["success"] += 1
            elif a.get("outcome") == "rejected_local":
                role_bucket["rejected_local"] += 1
            else:
                role_bucket["failed"] += 1
            if a.get("was_failover"):
                fallback_count += 1
            if (a.get("logical_attempt") or 1) > 1:
                retry_count += 1
            if a.get("http_status") is not None:
                code = str(a["http_status"])
                by_http_status[code] = by_http_status.get(code, 0) + 1
            if a.get("http_status") == 429 or a.get("reason") == "rate_limit":
                rate_limit_count += 1

    return {
        "turns": n,
        "panel_turns": len(panel_turns),
        "judge_first_public_text_ms": {
            "count": len(first_public),
            "without_text": n - len(first_public),
            "p50": percentile(first_public, 50),
            "p95": percentile(first_public, 95),
        },
        "judge_first_delivered_text_ms": {
            "count": len(first_delivered),
            "p50": percentile(first_delivered, 50),
            "p95": percentile(first_delivered, 95),
        },
        "total_ms": {
            "all": {"count": len(total_all), "p50": percentile(total_all, 50), "p95": percentile(total_all, 95)},
            "success": {"count": len(total_success), "p50": percentile(total_success, 50), "p95": percentile(total_success, 95)},
            "partial_timeout": {
                "count": len(total_partial_timeout),
                "p50": percentile(total_partial_timeout, 50),
                "p95": percentile(total_partial_timeout, 95),
            },
            "error_or_cancelled": {"count": len(total_error), "p50": percentile(total_error, 50), "p95": percentile(total_error, 95)},
        },
        "dispatches_per_turn": {
            "logical_avg": round(statistics.mean(logical_dispatches), 3),
            "logical_total": sum(logical_dispatches),
            "http_avg": round(statistics.mean(http_dispatches), 3),
            "http_total": sum(http_dispatches),
            "by_role": by_role,
            "fallback_attempts": fallback_count,
            "retry_attempts": retry_count,
            "rate_limits": rate_limit_count,
            "by_http_status": by_http_status,
        },
        "partial_failure_rate": round(len(partial_failures) / len(panel_turns), 4) if panel_turns else 0.0,
        "zero_proposal_rate": round(len(zero_proposals) / len(panel_turns), 4) if panel_turns else 0.0,
        "terminal_outcomes": by_outcome,
        "grounding_searches_total": sum(int(s.get("grounding_searches_count", 0)) for s in summaries),
    }
