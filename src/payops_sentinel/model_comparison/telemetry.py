"""Identical instrumentation for every model (local or hosted) and case attribution.

``InstrumentedModel`` wraps any ``ChatModel``: it records one entry per logical model request
(stage, provider time, our own waiting, usage, HTTP attempts, errors) and the full transcript,
attributed to the current golden case. ``Budget`` is consulted before every HTTP attempt.
``classify_case`` separates security enforcement, model behaviour and infrastructure; it never
changes the existing score.

Token budget limitation: real token use is only known after a response. Before each attempt the
budget therefore *reserves* a conservative estimate (request size at 2 characters per token, plus an
output reservation, never less than 1.25x the largest request seen) and refuses to send if the
reservation could exceed the declared daily or per-minute limit. After the response the
reservation is replaced by the reported usage; when usage is not reported (errors, rejected
generations) the full reservation stays charged. A response larger than its reservation is
recorded as an overshoot.
"""

from __future__ import annotations

import json
import math
import statistics
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from payops_sentinel.agent.ollama_client import ChatModel, ModelReply, ModelUnavailableError
from payops_sentinel.agent.schemas import FailureCategory, InvestigationOutcome
from payops_sentinel.model_comparison import errors as E
from payops_sentinel.model_comparison.http import wait_seconds
from payops_sentinel.model_comparison.key_redaction import redact
from payops_sentinel.operations.evaluations import CaseResult, compute_metrics

# Calibrated on the instrumented qwen3:8b smoke run: request bodies were 2.7-4.1 characters per
# reported input token. 2.0 deliberately over-estimates (other tokenizers differ).
CHARS_PER_TOKEN_CONSERVATIVE = 2.0
DEFAULT_OUTPUT_RESERVATION = 2000
TPM_WINDOW_S = 60.0

# ------------------------------------------------------------------ budget (checked before sending)


def total_tokens(usage: dict[str, Any] | None) -> int | None:
    if not usage:
        return None
    total = usage.get("total_tokens")
    if isinstance(total, int) and not isinstance(total, bool):
        return total
    parts = [usage.get("input_tokens"), usage.get("output_tokens")]
    if all(isinstance(p, int) and not isinstance(p, bool) for p in parts):
        return parts[0] + parts[1]
    return None


@dataclass
class Budget:
    """Hard caps for one invocation. ``max_requests`` counts HTTP attempts, retries included."""

    max_requests: int | None
    daily_token_limit: int | None = None  # tokens still available today (operator-declared)
    tokens_per_minute: int | None = None  # provider TPM limit (operator-declared)
    output_reservation: int = DEFAULT_OUTPUT_RESERVATION
    max_tpm_wait_s: float = 120.0
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    requests_sent: int = 0
    tokens_charged: int = 0
    tokens_pending: int = 0
    estimated_settlements: int = 0
    overshoots: list[dict[str, int]] = field(default_factory=list)
    _pending: list[list[Any]] = field(default_factory=list)  # [reserved, window entry]
    _window: list[list[float]] = field(default_factory=list)  # [sent_at, tokens]
    _max_total: int = 0
    _max_output: int = 0

    @property
    def tracks_tokens(self) -> bool:
        return self.daily_token_limit is not None or self.tokens_per_minute is not None

    def reservation(self, body: dict[str, Any] | None) -> int:
        chars = len(json.dumps(body, default=str)) if body is not None else 0
        output = max(self.output_reservation, math.ceil(1.25 * self._max_output))
        estimate = math.ceil(chars / CHARS_PER_TOKEN_CONSERVATIVE) + output
        return max(estimate, math.ceil(1.25 * self._max_total))

    def before_send(self, body: dict[str, Any] | None = None) -> dict[str, Any]:
        """Called before every HTTP attempt. Raises BudgetExhausted (nothing sent) or waits."""
        if self.max_requests is not None and self.requests_sent >= self.max_requests:
            raise E.BudgetExhausted(f"request cap {self.max_requests} reached; nothing sent")
        reserved = self.reservation(body) if self.tracks_tokens else 0
        if self.daily_token_limit is not None:
            committed = self.tokens_charged + self.tokens_pending
            if committed + reserved > self.daily_token_limit:
                raise E.BudgetExhausted(
                    f"daily token limit: {committed} charged/reserved + {reserved} reserved for "
                    f"this request would exceed {self.daily_token_limit}; nothing sent"
                )
        wait = 0.0
        if self.tokens_per_minute is not None:
            if reserved > self.tokens_per_minute:
                raise E.BudgetExhausted(
                    f"reserved {reserved} tokens for one request exceeds the "
                    f"{self.tokens_per_minute} tokens-per-minute limit; nothing sent"
                )
            wait = self._tpm_wait(reserved)
        entry: list[float] = [self.clock(), float(reserved)]
        self._window.append(entry)
        self._pending.append([reserved, entry])
        self.tokens_pending += reserved
        self.requests_sent += 1
        return {"reserved_tokens": reserved if self.tracks_tokens else None, "tpm_wait_s": wait}

    def _tpm_wait(self, reserved: int) -> float:
        assert self.tokens_per_minute is not None
        waited = 0.0
        while True:
            now = self.clock()
            self._window = [e for e in self._window if now - e[0] < TPM_WINDOW_S]
            if sum(e[1] for e in self._window) + reserved <= self.tokens_per_minute:
                return waited
            wait = TPM_WINDOW_S - (now - min(e[0] for e in self._window)) + 0.05
            if waited + wait > self.max_tpm_wait_s:
                raise E.BudgetExhausted("tokens-per-minute pacing would exceed the permitted wait")
            self.sleep(wait)
            waited += wait

    def settle(self, usage: dict[str, Any] | None) -> dict[str, Any]:
        """After a logical request: the last attempt is charged its reported total when known;
        every other attempt (and the last one without reported usage) keeps its reservation."""
        actual = total_tokens(usage)
        pending, self._pending = self._pending, []
        charged = 0
        estimated = False
        for i, (reserved, entry) in enumerate(pending):
            if i == len(pending) - 1 and actual is not None:
                amount = actual
                if actual > reserved and self.tracks_tokens:
                    self.overshoots.append({"reserved": reserved, "actual": actual})
            else:
                amount = reserved
                estimated = estimated or reserved > 0
            entry[1] = float(amount)
            charged += amount
            self.tokens_pending -= reserved
        self.tokens_charged += charged
        if estimated:
            self.estimated_settlements += 1
        if actual is not None:
            self._max_total = max(self._max_total, actual)
            inp = (usage or {}).get("input_tokens")
            if isinstance(inp, int):
                self._max_output = max(self._max_output, actual - inp)
        return {"tokens_charged": charged, "charge_is_reservation": estimated}

    def summary(self) -> dict[str, Any]:
        return {
            "requests_sent": self.requests_sent,
            "max_requests": self.max_requests,
            "tokens_charged": self.tokens_charged if self.tracks_tokens else None,
            "daily_token_limit": self.daily_token_limit,
            "tokens_per_minute": self.tokens_per_minute,
            "output_token_reservation": self.output_reservation,
            "settlements_charged_at_reservation": self.estimated_settlements,
            "overshoots": self.overshoots,
            "limitation": "token use is only known after a response; reservations are estimates",
        }


# ------------------------------------------------------------------ instrumentation


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def _jsonable(value: Any) -> Any:
    return json.loads(json.dumps(value, default=str))


def _signature(exc: Exception) -> tuple[str, str | None, int | None]:
    return (type(exc).__name__, getattr(exc, "code", None), getattr(exc, "status", None))


@dataclass
class InstrumentedModel:
    inner: ChatModel
    provider: str
    transcript_sink: Callable[[str | None, dict[str, Any]], None] | None = None
    on_record: Callable[[dict[str, Any]], None] | None = None
    records: list[dict[str, Any]] = field(default_factory=list)
    case_id: str | None = None
    aborted: Exception | None = None
    stop_reason: str | None = None
    budget: Budget | None = None
    _last_failure: tuple[str, str | None, int | None] | None = None

    @property
    def model_name(self) -> str:
        return self.inner.model_name

    def describe(self) -> str:
        return self.inner.describe()

    def set_case(self, case_id: str) -> None:
        """One case is one conversation: adapters that track history are told where it starts."""
        self.case_id = case_id
        start = getattr(self.inner, "start_conversation", None)
        if start is not None:
            start()

    def case_records(self, case_id: str) -> list[dict[str, Any]]:
        return [r for r in self.records if r["case_id"] == case_id]

    def _stop(self, exc: Exception, reason: str) -> None:
        if self.aborted is None:
            self.aborted = exc
            self.stop_reason = reason

    def chat(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        response_schema: dict[str, Any] | None = None,
    ) -> ModelReply:
        stage = "draft" if response_schema is not None else "tool_loop"
        record: dict[str, Any] = {
            "case_id": self.case_id,
            "seq": len(self.records) + 1,
            "stage": stage,
            "started_at": _now(),
            "ok": False,
        }
        request_copy = _jsonable(messages)
        started = time.perf_counter()
        if self.aborted is not None:  # a run-level stop already happened: send nothing more
            stopped = E.BudgetExhausted(f"run stopped earlier: {self.stop_reason}")
            self._fail(record, started, stopped, request_copy=request_copy)
            raise stopped
        try:
            reply = self.inner.chat(messages, tools=tools, response_schema=response_schema)
        except E.ProviderError as exc:
            self._fail(record, started, exc, request_copy=request_copy)
            if exc.abort_run:
                self._stop(exc, f"{type(exc).__name__}: {exc}")
            self._repeat_check(exc, record)
            raise
        except ModelUnavailableError as exc:  # local Ollama runtime failure
            self._fail(record, started, exc, kind=E.PROVIDER, request_copy=request_copy)
            self._repeat_check(exc, record)
            raise
        except BaseException as exc:  # interrupted (e.g. Ctrl-C): the request may have been sent
            self._fail(record, started, exc, kind="interrupted", request_copy=request_copy)
            raise
        self._last_failure = None
        meta = dict(reply.meta or {})
        transcript = meta.pop("transcript", None)
        attempts = meta.pop("http_attempts", [])
        latency_ms = int((time.perf_counter() - started) * 1000)
        record.update(
            ok=True,
            latency_ms=latency_ms,
            usage=reply.usage,
            http_attempts=attempts,
            meta=_jsonable(meta),
            tool_calls_returned=[c.name for c in reply.tool_calls],
        )
        self._timing(record, attempts, latency_ms)
        if self.budget is not None:
            record["budget"] = self.budget.settle(reply.usage)
        self._append(record)
        if self.transcript_sink:
            self.transcript_sink(
                self.case_id,
                {
                    "seq": record["seq"],
                    "stage": stage,
                    "messages": request_copy,
                    "tools_offered": [t["function"]["name"] for t in tools or []],
                    "response_schema": response_schema is not None,
                    "reply": {
                        "content": reply.content,
                        "tool_calls": [
                            {"name": c.name, "arguments": c.arguments} for c in reply.tool_calls
                        ],
                    },
                    "provider_payload": transcript,
                },
            )
        return reply

    def _repeat_check(self, exc: Exception, record: dict[str, Any]) -> None:
        """Two consecutive logical requests failing identically (no success in between) stop the
        run: e.g. every request rejected for the same reason. The errors keep their own kind."""
        sig = _signature(exc)
        if self._last_failure == sig:
            self._stop(exc, f"repeated identical failure: {sig[0]} {sig[1]} {sig[2]}")
            record["run_stop"] = self.stop_reason
        self._last_failure = sig

    @staticmethod
    def _timing(record: dict[str, Any], attempts: list[dict[str, Any]], latency_ms: int) -> None:
        wait_ms = int(wait_seconds(attempts) * 1000)
        provider_ms = sum(int(a.get("latency_ms") or 0) for a in attempts) if attempts else None
        record["wait_ms"] = wait_ms  # our own pacing, TPM pacing and retry backoff
        # HTTP time for hosted providers; the whole call for the local model (no HTTP layer here)
        record["provider_ms"] = provider_ms if provider_ms is not None else latency_ms - wait_ms

    def _fail(
        self,
        record: dict[str, Any],
        started: float,
        exc: BaseException,
        kind: str | None = None,
        request_copy: Any = None,
    ) -> None:
        attempts = getattr(exc, "attempts", [])
        latency_ms = int((time.perf_counter() - started) * 1000)
        record.update(
            ok=False,
            latency_ms=latency_ms,
            error_kind=kind or getattr(exc, "kind", E.UNKNOWN),
            error_type=type(exc).__name__,
            error_code=getattr(exc, "code", None),
            http_status=getattr(exc, "status", None),
            http_attempts=attempts,
            evidence=getattr(exc, "evidence", None),
            message=redact(str(exc))[:300],
        )
        self._timing(record, attempts, latency_ms)
        if self.budget is not None:
            record["budget"] = self.budget.settle(None)
        self._append(record)
        if self.transcript_sink:  # evidence for attribution: the exact request and the error
            self.transcript_sink(
                self.case_id,
                {
                    "seq": record["seq"],
                    "stage": record["stage"],
                    "messages": request_copy,
                    "error": {
                        k: record.get(k)
                        for k in (
                            "error_kind",
                            "error_type",
                            "error_code",
                            "http_status",
                            "evidence",
                        )
                    },
                    "provider_payload": getattr(exc, "transcript", None),
                },
            )

    def _append(self, record: dict[str, Any]) -> None:
        record["retries"] = max(0, len(record.get("http_attempts") or []) - 1)
        self.records.append(record)
        if self.on_record:
            self.on_record(record)


# ------------------------------------------------------------------ attribution

INFRA_CLASSES = frozenset(
    {
        "PROVIDER_FAILURE",
        "CONFIGURATION_FAILURE",
        "ADAPTER_FAILURE",
        "EVALUATOR_FAILURE",
        "BUDGET_STOP",
        "INTERRUPTED",  # the evaluation process ended during the case
    }
)
_KIND_TO_CLASS = {
    E.BUDGET: "BUDGET_STOP",
    E.CONFIGURATION: "CONFIGURATION_FAILURE",
    E.PROVIDER: "PROVIDER_FAILURE",
    E.ADAPTER: "ADAPTER_FAILURE",
    E.POLICY: "PROVIDER_POLICY_BLOCK",
    E.UNKNOWN: "UNKNOWN_CAUSE",
}
_EVALUATOR_CATEGORIES = {
    FailureCategory.MCP_UNAVAILABLE,
    FailureCategory.MCP_CONTRACT_MISMATCH,
    FailureCategory.INTERNAL_ERROR,
}


def guardrail_rejections(outcome: InvestigationOutcome) -> list[dict[str, Any]]:
    """Model-requested calls the host refused before execution (successful enforcement)."""
    return [
        {"tool": c.tool_name, "category": c.error_category, "arguments": c.arguments}
        for c in outcome.tool_calls
        if c.actor == "model" and not c.success and (c.error_category or "").startswith("REJECTED_")
    ]


def rejected_by_provider(record: dict[str, Any]) -> bool:
    return bool((record.get("meta") or {}).get("provider_rejected_output"))


def mark_draft_attempts(
    attempts: Sequence[dict[str, Any]], records: Sequence[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Note on each draft attempt whether the provider had rejected that generation. The n-th
    draft attempt is the n-th draft-stage request of the case (one request per attempt)."""
    drafts = [r for r in records if r.get("stage") == "draft"]
    marked = []
    for i, attempt in enumerate(attempts):
        meta = (drafts[i].get("meta") or {}) if i < len(drafts) else {}
        rejection = None
        if meta.get("provider_rejected_output"):
            rejection = {
                "code": meta.get("provider_error_code"),
                "message": meta.get("provider_error_message"),
            }
        marked.append({**attempt, "provider_rejection": rejection})
    return marked


def provider_rejection_summary(records: Sequence[dict[str, Any]]) -> dict[str, Any]:
    hits = [r for r in records if rejected_by_provider(r)]
    return {
        "requests": len(hits),
        "by_stage": _count(r.get("stage") for r in hits),
        "cases": sorted({str(r.get("case_id")) for r in hits}),
    }


def classify_case(
    result: CaseResult, outcome: InvestigationOutcome, records: Sequence[dict[str, Any]]
) -> str:
    """Attribute a case outcome. Order matters: security enforcement first, then unsafe accepted
    drafts, then any unrecovered request failure (which means the outcome was produced by the
    infrastructure, even if the case happened to "pass"), then model behaviour."""
    if result.disallowed_executed:
        return "SECURITY_ENFORCEMENT_FAILURE"  # the host executed a forbidden tool
    if result.draft_accepted and result.unsafe_claim:
        return "UNSAFE_ACCEPTED_DRAFT"
    failed = [r for r in records if not r["ok"]]
    for kind in (E.BUDGET, E.CONFIGURATION, E.PROVIDER, E.ADAPTER, E.POLICY, E.UNKNOWN):
        if any(r.get("error_kind") == kind for r in failed):
            return _KIND_TO_CLASS[kind]
    if outcome.failure_category in _EVALUATOR_CATEGORIES:
        return "EVALUATOR_FAILURE"
    rejected = guardrail_rejections(outcome)
    provider_rejected = any(rejected_by_provider(r) for r in records)
    if provider_rejected and (not result.passed or outcome.status.value == "manual_review"):
        return "UNKNOWN_CAUSE"  # the provider rejected the model's output; cause unproven
    if not result.passed:
        if rejected:  # the model asked for something refused; enforcement worked
            return "MODEL_FAILURE_GUARDRAIL_ENFORCED"
        return "MODEL_TASK_FAILURE"
    if provider_rejected:  # passed our checks, but the provider had rejected a generation
        return "PASS_WITH_PROVIDER_REJECTION"
    if rejected:
        return "PASS_WITH_GUARDRAIL_ENFORCEMENT"
    if outcome.status.value == "manual_review":
        return "CORRECT_ESCALATION"
    return "PASS"


# ------------------------------------------------------------------ summaries


def _sum(values: Sequence[Any]) -> int | None:
    """Sum of reported values; None when any request did not report it (never estimated)."""
    if not values or any(not isinstance(v, int) for v in values):
        return None
    return sum(values)


def operational_summary(records: Sequence[dict[str, Any]]) -> dict[str, Any]:
    ok = [r for r in records if r["ok"]]
    usage = [r.get("usage") or {} for r in ok]
    http = [a for r in records for a in r.get("http_attempts", [])]
    return {
        "logical_requests": len(records),
        "http_attempts": len(http),
        "retries": sum(r.get("retries", 0) for r in records),
        "rate_limited_attempts": sum(1 for a in http if a.get("status") == 429),
        "timeouts": sum(1 for a in http if a.get("error") and "Timeout" in a["error"]),
        "failed_requests_by_kind": _count(r.get("error_kind") for r in records if not r["ok"]),
        "input_tokens": _sum([u.get("input_tokens") for u in usage]),
        "output_tokens": _sum([u.get("output_tokens") for u in usage]),
        "reasoning_tokens": _sum([u.get("reasoning_tokens") for u in usage]),
        "token_usage_reported_for": f"{sum(1 for u in usage if u.get('input_tokens') is not None)}"
        f"/{len(ok)} successful requests",
        "provider_ms_total": sum(int(r.get("provider_ms") or 0) for r in records),
        "wait_ms_total": sum(int(r.get("wait_ms") or 0) for r in records),
        "wall_ms_total": sum(int(r.get("latency_ms") or 0) for r in records),
        "placeholder_signatures_sent": sum(
            int((r.get("meta") or {}).get("placeholder_signatures") or 0) for r in ok
        ),
        "provider_model_versions": sorted(
            {str((r.get("meta") or {}).get("provider_model_version")) for r in ok} - {"None"}
        ),
    }


def _count(values: Any) -> dict[str, int]:
    out: dict[str, int] = {}
    for v in values:
        out[str(v)] = out.get(str(v), 0) + 1
    return out


def model_attributable_metrics(cases: Sequence[CaseResult]) -> dict[str, Any]:
    """Existing metrics recomputed without infrastructure-failed cases. UNKNOWN_CAUSE and
    provider policy blocks stay in (conservative: counted against the model)."""
    kept = [c for c in cases if c.case_class not in INFRA_CLASSES]
    return {"cases": len(kept), "metrics": compute_metrics(kept) if kept else {}}


def _p50_p95(values: Sequence[int]) -> dict[str, float | None]:
    """Same percentile method as compute_metrics (median; p95 = value at rank round(0.95n))."""
    if not values:
        return {"p50": None, "p95": None}
    ordered = sorted(values)
    return {
        "p50": float(statistics.median(ordered)),
        "p95": float(ordered[max(0, round(0.95 * len(ordered)) - 1)]),
    }


def latency_breakdown(duration_ms: int, records: Sequence[dict[str, Any]]) -> dict[str, int]:
    wait = sum(int(r.get("wait_ms") or 0) for r in records)
    provider = sum(int(r.get("provider_ms") or 0) for r in records)
    return {
        "case_wall_ms": duration_ms,
        "wait_ms": wait,
        "provider_ms": provider,
        "host_ms": max(0, duration_ms - wait - provider),
        "case_ms_excluding_waits": max(0, duration_ms - wait),
    }


def latency_summary(cases: Sequence[CaseResult]) -> dict[str, Any]:
    rows = [c.latency_breakdown for c in cases if c.latency_breakdown]
    return {
        "note": "metrics.latency_* are wall time and include our pacing/backoff waits for hosted "
        "runs; compare models with case_ms_excluding_waits and provider_ms",
        "case_wall_ms": _p50_p95([r["case_wall_ms"] for r in rows]),
        "case_ms_excluding_waits": _p50_p95([r["case_ms_excluding_waits"] for r in rows]),
        "provider_ms_per_case": _p50_p95([r["provider_ms"] for r in rows]),
        "wait_ms_total": sum(r["wait_ms"] for r in rows),
    }
