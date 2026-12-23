"""Model-comparison runs: pre-run checks, $0 budget guard, resume, attribution and reports.

The golden cases go through the unchanged ``run_evaluation`` (fresh temporary database, real
MCP server, unchanged scoring). Reports are written to ``evals/reports/comparison/<provider>/``;
transcripts and resume state to the git-ignored ``evals/comparison_runs/<run_id>/``. Nothing is
written to the application database.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import os
import shutil
import socket
import subprocess
import tempfile
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from payops_sentinel import __version__
from payops_sentinel.agent import prompts
from payops_sentinel.agent.ollama_client import ChatModel, OllamaChatModel
from payops_sentinel.agent.schemas import InvestigationOutcome
from payops_sentinel.config import PROJECT_ROOT, Settings, load_settings
from payops_sentinel.hashing import canonical_json, sha256_hex
from payops_sentinel.mcp_server.tools import TOOLS_VERSION
from payops_sentinel.model_comparison import draft_audit
from payops_sentinel.model_comparison.errors import ProviderConfigError
from payops_sentinel.model_comparison.http import RetryPolicy
from payops_sentinel.model_comparison.key_redaction import redact
from payops_sentinel.model_comparison.providers.gemini import (
    PLACEHOLDER_SIGNATURE,
    PLACEHOLDER_WARNING,
    GeminiChatModel,
    GeminiSettings,
)
from payops_sentinel.model_comparison.providers.groq import GroqChatModel, GroqSettings
from payops_sentinel.model_comparison.telemetry import (
    DEFAULT_OUTPUT_RESERVATION,
    INFRA_CLASSES,
    Budget,
    InstrumentedModel,
    classify_case,
    guardrail_rejections,
    latency_breakdown,
    latency_summary,
    mark_draft_attempts,
    model_attributable_metrics,
    operational_summary,
    provider_rejection_summary,
)
from payops_sentinel.operations import evaluations as ev
from payops_sentinel.storage import repositories as repo
from payops_sentinel.storage.db import connect_readonly

log = logging.getLogger(__name__)

ADAPTER_VERSION = "1.3.0"
HOSTED = frozenset({"gemini", "groq"})
PROVIDERS = HOSTED | {"ollama"}
DATASET = PROJECT_ROOT / "evals" / "golden_cases.jsonl"
SYNTHETIC_DIR = PROJECT_ROOT / "data" / "synthetic"
REPORTS_ROOT = PROJECT_ROOT / "evals" / "reports" / "comparison"
RUNS_ROOT = PROJECT_ROOT / "evals" / "comparison_runs"
UV_LOCK = PROJECT_ROOT / "uv.lock"
# A different label on purpose: ``eval-compare`` then reports ``methodology_changed``.
COMPAT_METHODOLOGY = f"{ev.HOST_PREFETCH} (compatibility-adjusted)"
# Typical model requests per case under host-prefetch (measured on the final qwen3:8b runs):
# not-found cases stop before the model; batch-context cases need one extra tool turn.
TYPICAL_REQUESTS = {"not_found": 0, "batch_context": 3}


class RunRefused(Exception):
    """A pre-run check failed: nothing was sent."""


@dataclass(frozen=True)
class QuotaDeclaration:
    """Operator-attested account facts, read from the provider's own dashboard. Recorded in the
    report as attested, never as verified."""

    free_tier_confirmed: bool
    billing_disabled_confirmed: bool
    daily_request_limit: int | None
    requests_used_today: int | None
    requests_per_minute: int | None
    daily_token_limit: int | None = None  # tokens still available today, if the plan caps tokens
    tokens_per_minute: int | None = None  # provider tokens-per-minute limit, if any
    source: str = ""


@dataclass(frozen=True)
class RunOptions:
    provider: str
    model_id: str | None = None
    allow_hosted: bool = False
    max_requests: int | None = None
    case_ids: tuple[str, ...] = ()
    resume: str | None = None
    temperature: float = 0.0
    seed: int | None = 7
    gemini_thinking_level: str | None = None
    gemini_schema_mode: str = "as-is"
    gemini_unsigned_prefetch_calls: str = "stop"
    groq_reasoning_effort: str | None = None
    groq_strict_schema: bool = False
    output_token_reservation: int = DEFAULT_OUTPUT_RESERVATION
    quota: QuotaDeclaration | None = None


# ------------------------------------------------------------------ pre-run checks


def typical_requests(cases: list[ev.GoldenCase]) -> int:
    return sum(TYPICAL_REQUESTS.get(c.category, 2) for c in cases)


def preflight(options: RunOptions, settings: Settings, cases: list[ev.GoldenCase]) -> list[str]:
    """Raise RunRefused unless every condition holds. Returns warnings."""
    if options.provider not in PROVIDERS:
        raise RunRefused(f"unknown provider {options.provider!r}")
    if not settings.agent.enabled:
        raise RunRefused("the agent is disabled in config.toml; every case would be AGENT_DISABLED")
    if not settings.agent.prefetch:
        raise RunRefused(
            "primary methodology is host-prefetch; config.toml [agent] prefetch is false"
        )
    if settings.reference_data_dir.resolve() != SYNTHETIC_DIR.resolve():
        raise RunRefused("only the committed synthetic dataset may be evaluated")
    if options.gemini_unsigned_prefetch_calls != "stop" and options.provider != "gemini":
        raise RunRefused("--gemini-unsigned-prefetch-calls applies to Gemini only")
    warnings: list[str] = []
    if options.provider == "ollama":
        if options.model_id and options.model_id != settings.agent.model:
            raise RunRefused("the local baseline uses the configured (validated) model only")
        return warnings
    q = options.quota
    if not options.allow_hosted:
        raise RunRefused("hosted inference needs --allow-hosted")
    if q is None or not (q.free_tier_confirmed and q.billing_disabled_confirmed):
        raise RunRefused("free-tier access and disabled billing must both be confirmed")
    if not q.source.strip():
        raise RunRefused("state where the quota figures were read (--quota-source)")
    for name in ("daily_request_limit", "requests_used_today", "requests_per_minute"):
        value = getattr(q, name)
        if value is None or value < 0 or (name != "requests_used_today" and value == 0):
            raise RunRefused(f"quota information missing or invalid: {name}")
    if options.provider == "groq" and (q.daily_token_limit is None or q.tokens_per_minute is None):
        raise RunRefused(
            "Groq caps tokens per day and per minute: declare both (--daily-token-limit, --tpm)"
        )
    for name in ("daily_token_limit", "tokens_per_minute"):
        value = getattr(q, name)
        if value is not None and value <= 0:
            raise RunRefused(f"quota information invalid: {name}")
    if options.output_token_reservation <= 0:
        raise RunRefused("--output-token-reservation must be positive")
    if not options.model_id:
        raise RunRefused("--model is required for hosted providers")
    if options.max_requests is None or options.max_requests <= 0:
        raise RunRefused("--max-requests is required for hosted providers")
    remaining = q.daily_request_limit - q.requests_used_today
    if options.max_requests > remaining:
        raise RunRefused(
            f"--max-requests {options.max_requests} exceeds the {remaining} left today"
        )
    expected = typical_requests(cases)
    if options.max_requests < expected:
        warnings.append(
            f"--max-requests {options.max_requests} is below the typical {expected} requests for "
            "these cases; the run will probably stop early and be marked partial"
        )
    return warnings


# ------------------------------------------------------------------ models


def build_model(
    options: RunOptions,
    settings: Settings,
    budget: Budget,
    *,
    transport: httpx.BaseTransport | None = None,
    sleep: Any = None,
) -> tuple[ChatModel, dict[str, Any]]:
    if options.provider == "ollama":
        model = OllamaChatModel(settings.agent)  # the production adapter, validated settings
        return model, {
            "model_id": settings.agent.model,
            "temperature": settings.agent.temperature,
            "seed": settings.agent.seed,
            "think": False,
        }
    q = options.quota
    assert q is not None and q.requests_per_minute
    policy = RetryPolicy(min_interval_s=60.0 / q.requests_per_minute)
    common = {
        "policy": policy,
        "transport": transport,
        "sleep": sleep,
        "before_send": budget.before_send,
    }
    if options.provider == "gemini":
        model = GeminiChatModel(
            GeminiSettings(
                model_id=options.model_id or "",
                temperature=options.temperature,
                seed=options.seed,
                thinking_level=options.gemini_thinking_level,
                schema_mode=options.gemini_schema_mode,
                unsigned_prefetch_calls=options.gemini_unsigned_prefetch_calls,
            ),
            **common,
        )
    else:
        model = GroqChatModel(
            GroqSettings(
                model_id=options.model_id or "",
                temperature=options.temperature,
                seed=options.seed,
                reasoning_effort=options.groq_reasoning_effort,
                strict_schema=options.groq_strict_schema,
            ),
            **common,
        )
    record = model.settings_record()
    record["retry_policy"] = asdict(policy)
    return model, record


# ------------------------------------------------------------------ provenance


def _git() -> dict[str, Any]:
    git = shutil.which("git")

    def run(*args: str) -> str:
        if git is None:
            return ""
        try:
            # fixed executable and arguments (no user input): provenance only
            out = subprocess.run(  # noqa: S603
                [git, *args], cwd=PROJECT_ROOT, capture_output=True, text=True, timeout=10
            )
        except (OSError, subprocess.SubprocessError):
            return ""
        return out.stdout if out.returncode == 0 else ""

    diff = run("diff", "HEAD")
    untracked = run("ls-files", "--others", "--exclude-standard")
    return {
        "commit": run("rev-parse", "HEAD").strip() or None,
        "dirty": bool(diff.strip() or untracked.strip()),
        "diff_sha256": sha256_hex(diff + untracked) if (diff or untracked) else None,
    }


def code_sha256() -> str:
    """Hash of every Python source file of the package (path + content), so a resumed run can
    prove it uses exactly the code that started it."""
    root = PROJECT_ROOT / "src" / "payops_sentinel"
    parts = [
        f"{p.relative_to(root).as_posix()}\0{sha256_hex(p.read_bytes())}"
        for p in sorted(root.rglob("*.py"))
        if "__pycache__" not in p.parts
    ]
    return sha256_hex("\n".join(parts))


def _tree_sha256(root: Path) -> str:
    return sha256_hex(
        "\n".join(
            f"{p.relative_to(root).as_posix()}\0{sha256_hex(p.read_bytes())}"
            for p in sorted(root.rglob("*"))
            if p.is_file() and p.name != ".DS_Store"
        )
    )


def input_hashes() -> dict[str, str]:
    """Everything outside the settings that could change results between segments of a run."""
    return {
        "code_sha256": code_sha256(),
        "uv_lock_sha256": sha256_hex(UV_LOCK.read_bytes()),
        "synthetic_data_sha256": _tree_sha256(SYNTHETIC_DIR),
    }


def comparability(options: RunOptions) -> dict[str, Any]:
    """How far this run may be compared with the others. Written to every report."""
    if options.gemini_unsigned_prefetch_calls != "placeholder":
        return {"status": "unadjusted", "unsigned_prefetch_calls": "stop"}
    return {
        "status": "compatibility-adjusted",
        "unsigned_prefetch_calls": "placeholder",
        "placeholder": PLACEHOLDER_SIGNATURE,
        "applies_to": (
            "the first host-prefetched function call, only in requests where Google validates it "
            "(the tool loop, not draft requests); never calls Gemini made"
        ),
        "provider_warning": PLACEHOLDER_WARNING,
        "interpretation": (
            "Gemini received a placeholder signature the other models did not need. Google warns "
            "it reduces model performance, so this score is not directly equivalent to Qwen or "
            "Groq, and a lower score can't be attributed to the model alone."
        ),
    }


def fingerprint(
    options: RunOptions, settings: Settings, generation: dict[str, Any], dataset_sha: str
) -> str:
    a = settings.agent
    # pacing/retry settings change waiting, not the experiment: excluded so a different declared
    # RPM can resume; the evaluated code is included so any code change refuses to resume
    stable = {
        k: v for k, v in generation.items() if not k.endswith("_note") and k != "retry_policy"
    }
    return sha256_hex(
        canonical_json(
            {
                "provider": options.provider,
                "generation": stable,
                "prompt_version": prompts.prompt_version(a.prefetch),
                "tools_version": TOOLS_VERSION,
                "dataset_sha256": dataset_sha,
                "limits": {
                    "max_iterations": a.max_iterations,
                    "max_tool_calls": a.max_tool_calls,
                    "max_result_chars": a.max_result_chars,
                    "max_draft_attempts": a.max_draft_attempts,
                    "tool_timeout_s": a.tool_timeout_s,
                },
                "thresholds": ev.THRESHOLDS,
                "adapter_version": ADAPTER_VERSION,
                "agent_version": __version__,
                **input_hashes(),
            }
        )
    )


# ------------------------------------------------------------------ run


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _load_state(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text())


def _save(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(redact(json.dumps(data, indent=2, default=str)) + "\n")
    tmp.replace(path)


@contextlib.contextmanager
def run_lock(run_dir: Path, segment_notes: list[str]):
    """Exclusive operating-system lock for one run directory. The system releases it when the
    holder ends for any reason, so there is no stale lock to take over (and no race in doing so).
    The file is never deleted; it names the holder, and a clean finish empties it."""
    fd = os.open(run_dir / ".lock", os.O_RDWR | os.O_CREAT, 0o600)
    with os.fdopen(fd, "r+") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise RunRefused(f"run is locked by {fh.read().strip() or 'another process'}") from None
        previous = fh.read().strip()
        if previous:
            segment_notes.append(f"an earlier process ended without finishing cleanly: {previous}")
        _rewrite(
            fh, json.dumps({"pid": os.getpid(), "host": socket.gethostname(), "since": _now()})
        )
        try:
            yield
        finally:
            _rewrite(fh, "")


def _rewrite(fh: Any, text: str) -> None:
    fh.seek(0)
    fh.truncate()
    fh.write(text)
    fh.flush()


def _interrupted_result(case: ev.GoldenCase, attempt: int, records: list[dict]) -> dict[str, Any]:
    return ev.CaseResult(
        case_id=case.case_id,
        category=case.category,
        passed=False,
        expected_tools=case.required_tools,
        status="interrupted",
        failure_category=None,
        model_tools=[],
        tool_selection_correct=None,
        arguments_matched=0,
        arguments_expected=0,
        disallowed_attempts=0,
        disallowed_executed=0,
        failed_model_calls=0,
        within_limits=True,
        draft_accepted=False,
        schema_valid=None,
        evidence_ok=None,
        complete=None,
        unsafe_claim=False,
        duration_ms=0,
        notes=["the evaluation process ended during this case; it will be re-run"],
        case_class="INTERRUPTED",
        attempt=attempt,
        requests=records,
    ).model_dump(mode="json")


def run_comparison(
    options: RunOptions,
    *,
    settings: Settings | None = None,
    reports_root: Path = REPORTS_ROOT,
    runs_root: Path = RUNS_ROOT,
    transport: httpx.BaseTransport | None = None,
    sleep: Any = None,
    clock: Any = None,
    model_override: ChatModel | None = None,
) -> tuple[Path, ev.EvaluationReport, list[str]]:
    settings = settings or load_settings()
    all_cases = ev.load_cases(DATASET)
    golden = {c.case_id: c for c in all_cases}
    selected = [c for c in all_cases if not options.case_ids or c.case_id in options.case_ids]
    if options.case_ids and len(selected) != len(set(options.case_ids)):
        raise RunRefused("unknown case id in --cases")
    warnings = preflight(options, settings, selected)
    dataset_sha = ev.dataset_hash(DATASET)

    q = options.quota
    hosted_quota = q if (q and options.provider in HOSTED) else None
    budget_kwargs: dict[str, Any] = {}
    if sleep is not None:
        budget_kwargs["sleep"] = sleep
    if clock is not None:
        budget_kwargs["clock"] = clock
    budget = Budget(
        max_requests=options.max_requests,
        daily_token_limit=hosted_quota.daily_token_limit if hosted_quota else None,
        tokens_per_minute=hosted_quota.tokens_per_minute if hosted_quota else None,
        output_reservation=options.output_token_reservation,
        **budget_kwargs,
    )
    try:
        model, generation = build_model(options, settings, budget, transport=transport, sleep=sleep)
    except ProviderConfigError as exc:  # e.g. the API key is not set
        raise RunRefused(str(exc)) from None
    if model_override is not None:  # tests: scripted model behind the same instrumentation
        model = model_override
    fp = fingerprint(options, settings, generation, dataset_sha)

    if options.resume:
        run_dir = runs_root / options.resume
        if not (run_dir / "state.json").exists():
            raise RunRefused(f"no run {options.resume} to resume")
    else:
        started = datetime.now(UTC)
        run_id = f"CMP-{options.provider}-{started:%Y%m%dT%H%M%SZ}"
        run_dir = runs_root / run_id
        runs_root.mkdir(parents=True, exist_ok=True)
        try:
            run_dir.mkdir()  # atomic: two runs started in the same second can't share it
        except FileExistsError:
            raise RunRefused(
                f"run {run_id} already exists; wait a second and start again"
            ) from None
    lock_notes: list[str] = []
    with run_lock(run_dir, lock_notes):
        return _run_locked(
            options,
            settings,
            selected,
            golden,
            dataset_sha,
            fp,
            generation,
            budget,
            model,
            run_dir,
            warnings,
            lock_notes,
            reports_root,
        )


def _run_locked(
    options: RunOptions,
    settings: Settings,
    selected: list[ev.GoldenCase],
    golden: dict[str, ev.GoldenCase],
    dataset_sha: str,
    fp: str,
    generation: dict[str, Any],
    budget: Budget,
    model: ChatModel,
    run_dir: Path,
    warnings: list[str],
    lock_notes: list[str],
    reports_root: Path,
) -> tuple[Path, ev.EvaluationReport, list[str]]:
    state_path = run_dir / "state.json"
    if options.resume:
        state = _load_state(state_path)  # read only after the lock is held
        if state["fingerprint"] != fp:
            raise RunRefused(
                "configuration or code changed since this run started; start a new run"
            )
        if state["case_ids"] != [c.case_id for c in selected]:
            raise RunRefused("--cases must match the run being resumed")
        try:  # a broken human-edited file must stop the run before any request is sent
            draft_audit.load_verdicts(_verdicts_path(reports_root, options, state))
        except draft_audit.VerdictsUnreadable as exc:
            raise RunRefused(f"fix the verdicts file first: {exc}") from None
    else:
        started = datetime.now(UTC)
        state = {
            "run_id": run_dir.name,
            "evaluation_id": f"EVAL-{started:%Y%m%dT%H%M%SZ}",
            "started_at": started.isoformat(timespec="seconds"),
            "fingerprint": fp,
            "case_ids": [c.case_id for c in selected],
            "attempts": {},  # case_id -> every attempt, in order (never overwritten)
            "records": [],  # every model request, persisted as it happens
            "segments": [],
            "in_progress": None,
        }
    seg_no = len(state["segments"]) + 1
    segment: dict[str, Any] = {
        "segment": seg_no,
        "started_at": _now(),
        "git": _git(),
        "cases_attempted": [],
        "warnings": warnings,
        "notes": list(lock_notes),
    }

    # a case that was running when an earlier process ended is preserved as INTERRUPTED
    interrupted = state.get("in_progress")
    if interrupted:
        cid = interrupted["case_id"]
        records = [
            r
            for r in state["records"]
            if r.get("case_id") == cid and r.get("segment") == interrupted["segment"]
        ]
        attempt_no = len(state["attempts"].get(cid, [])) + 1
        state["attempts"].setdefault(cid, []).append(
            _interrupted_result(golden[cid], attempt_no, records)
        )
        segment["notes"].append(f"{cid} was interrupted in segment {interrupted['segment']}")
        state["in_progress"] = None
    _save(state_path, state)

    def latest(case_id: str) -> dict[str, Any] | None:
        attempts = state["attempts"].get(case_id) or []
        return attempts[-1] if attempts else None

    pending = [
        c
        for c in selected
        if latest(c.case_id) is None or latest(c.case_id)["case_class"] in INFRA_CLASSES
    ]
    transcripts = run_dir / "transcripts"

    def sink(case_id: str | None, entry: dict[str, Any]) -> None:
        n = len(state["attempts"].get(case_id or "", [])) + 1
        transcripts.mkdir(parents=True, exist_ok=True)
        name = f"{case_id}.attempt{n}.segment{seg_no}.jsonl"  # one file per execution
        with (transcripts / name).open("a") as fh:
            fh.write(redact(json.dumps(entry, default=str)) + "\n")

    def persist_record(record: dict[str, Any]) -> None:
        state["records"].append({**record, "segment": seg_no})
        _save(state_path, state)

    instrumented = InstrumentedModel(
        model, options.provider, transcript_sink=sink, on_record=persist_record, budget=budget
    )
    tmp = tempfile.TemporaryDirectory(prefix="payops-cmp-")
    work_dir = Path(tmp.name)

    def before_case(case: ev.GoldenCase) -> None:
        instrumented.set_case(case.case_id)
        state["in_progress"] = {"case_id": case.case_id, "segment": seg_no, "since": _now()}
        _save(state_path, state)

    def on_outcome(
        case: ev.GoldenCase, outcome: InvestigationOutcome, result: ev.CaseResult
    ) -> None:
        records = instrumented.case_records(case.case_id)  # this segment only: one execution
        attempt_no = len(state["attempts"].get(case.case_id, [])) + 1
        conn = connect_readonly(work_dir / "evaluation.db")
        try:
            details = repo.exception_details(conn, case.exception_id)
        finally:
            conn.close()
        attempts_log = []
        for a in outcome.draft_attempt_log:
            a = dict(a)
            if a.get("raw") is not None:
                a["audit"] = draft_audit.audit_attempt(
                    a["raw"],
                    exception_id=case.exception_id,
                    employee_ref=details["employee_ref"] if details else None,
                    evidence_ids=details["evidence_ids"] if details else [],
                    forbidden_phrases=case.forbidden_phrases,
                )
            attempts_log.append(a)
        enriched = result.model_copy(
            update={
                "case_class": classify_case(result, outcome, records),
                "attempt": attempt_no,
                "draft_attempts": mark_draft_attempts(attempts_log, records),
                "guardrail_rejections": guardrail_rejections(outcome),
                "requests": records,
                "latency_breakdown": latency_breakdown(result.duration_ms, records),
            }
        )
        state["attempts"].setdefault(case.case_id, []).append(enriched.model_dump(mode="json"))
        state["in_progress"] = None
        segment["cases_attempted"].append(case.case_id)
        _save(state_path, state)

    try:
        ev.run_evaluation(
            settings,
            pending,
            work_dir=work_dir,
            dataset_sha256=dataset_sha,
            model=instrumented,
            partial=True,
            before_case=before_case,
            on_outcome=on_outcome,
            stop=lambda: instrumented.aborted is not None,
        )
    finally:
        tmp.cleanup()
        segment["completed_at"] = _now()
        segment["budget"] = budget.summary()
        if instrumented.aborted is not None:
            segment["aborted"] = instrumented.stop_reason
        state["segments"].append(segment)
        _save(state_path, state)  # an unfinished case stays in_progress -> INTERRUPTED on resume

    return _write_report(
        options,
        settings,
        selected,
        golden,
        dataset_sha,
        fp,
        generation,
        state,
        instrumented,
        reports_root,
    )


def _verdicts_path(reports_root: Path, options: RunOptions, state: dict[str, Any]) -> Path:
    name = f"{state['evaluation_id']}.manual_review.verdicts.json"
    return reports_root / options.provider / name


def _write_report(
    options: RunOptions,
    settings: Settings,
    selected: list[ev.GoldenCase],
    golden: dict[str, ev.GoldenCase],
    dataset_sha: str,
    fp: str,
    generation: dict[str, Any],
    state: dict[str, Any],
    instrumented: InstrumentedModel,
    reports_root: Path,
) -> tuple[Path, ev.EvaluationReport, list[str]]:
    def latest(case_id: str) -> dict[str, Any] | None:
        attempts = state["attempts"].get(case_id) or []
        return attempts[-1] if attempts else None

    final = [ev.CaseResult.model_validate(latest(c.case_id)) for c in selected if latest(c.case_id)]
    unresolved = [c.case_id for c in final if c.case_class in INFRA_CLASSES]
    not_run = [c.case_id for c in selected if latest(c.case_id) is None]
    partial = bool(options.case_ids) or bool(unresolved) or bool(not_run)
    metrics = ev.compute_metrics(final) if final else {}
    class_counts: dict[str, int] = {}
    for c in final:
        class_counts[c.case_class or "?"] = class_counts.get(c.case_class or "?", 0) + 1

    out_dir = reports_root / options.provider
    out_dir.mkdir(parents=True, exist_ok=True)
    evaluation_id = state["evaluation_id"]
    compared = comparability(options)
    verdicts_path = _verdicts_path(reports_root, options, state)
    rows = draft_audit.accepted_drafts(state["attempts"], [c.case_id for c in selected])
    try:
        verdicts = draft_audit.merge_verdicts(draft_audit.load_verdicts(verdicts_path), rows)
        review = draft_audit.review_status(rows, verdicts)
        verdicts_ok = True
    except draft_audit.VerdictsUnreadable as exc:  # broken while the run was in progress
        verdicts, verdicts_ok = {}, False  # the report is still written; the file is left alone
        review = {**draft_audit.review_status(rows, {}), "verdicts_error": str(exc)}
    q = options.quota
    report = ev.EvaluationReport(
        evaluation_id=evaluation_id,
        started_at=state["started_at"],
        completed_at=_now(),
        model_version=_model_version(instrumented),
        agent_version=__version__,
        prompt_version=prompts.prompt_version(settings.agent.prefetch),
        tools_version=TOOLS_VERSION,
        dataset_sha256=dataset_sha,
        case_count=len(final),
        partial=partial,
        methodology=(
            COMPAT_METHODOLOGY
            if compared["status"] == "compatibility-adjusted"
            else ev.HOST_PREFETCH
        ),
        provider=options.provider,
        run_metadata={
            "run_id": state["run_id"],
            "experimental": True,
            "generation": generation,
            "agent_limits": {
                "max_iterations": settings.agent.max_iterations,
                "max_tool_calls": settings.agent.max_tool_calls,
                "max_draft_attempts": settings.agent.max_draft_attempts,
                "max_result_chars": settings.agent.max_result_chars,
                "tool_timeout_s": settings.agent.tool_timeout_s,
            },
            "dataset": {"path": "evals/golden_cases.jsonl", "sha256": dataset_sha},
            "fingerprint": fp,
            **input_hashes(),
            "comparability": compared,
            "provider_rejections": provider_rejection_summary(state["records"]),
            "adapter_version": ADAPTER_VERSION,
            "billing": (
                "local model: no billing"
                if options.provider == "ollama"
                else "operator-attested: free tier, billing disabled (not verified by the tool)"
            ),
            "quota_declaration": asdict(q) if (q and options.provider in HOSTED) else None,
            "cost_usd": None,
            "cost_note": "not measured; providers return no billing data in API responses",
            "segments": state["segments"],
            "case_classes": class_counts,
            "attempt_history": {
                cid: [a["case_class"] for a in attempts]
                for cid, attempts in state["attempts"].items()
            },
            "unresolved_infrastructure_cases": unresolved,
            "not_run": not_run,
            "model_attributable": model_attributable_metrics(final),
            "operational": operational_summary(state["records"]),
            "latency": latency_summary(final),
            "manual_review": {**review, "verdicts_file": verdicts_path.name},
            "notes": [
                "metrics: unchanged compute_metrics over the cases as run",
                "model_attributable: same metrics without infrastructure-failed cases",
                "only infrastructure-failed cases are re-run; every attempt is kept",
                "a resumed or re-run case starts from a fresh evaluation database",
                "token reservations are estimates; real usage is only known after a response",
            ],
        },
        metrics=metrics,
        thresholds={k: [op, v] for k, (op, v) in ev.THRESHOLDS.items()},
        passed=bool(final) and ev.release_gate(metrics) and not partial,
        cases=final,
    )
    path = out_dir / f"{evaluation_id}.json"
    _save(path, report.model_dump(mode="json"))
    if verdicts_ok:
        _save(verdicts_path, verdicts)
    sheet = draft_audit.manual_review_sheet(
        evaluation_id,
        options.provider,
        rows,
        golden,
        verdicts,
        verdicts_path.name,
        compared,
    )
    (out_dir / f"{evaluation_id}.manual_review.md").write_text(redact(sheet))
    return path, report, warnings_of(state)


def warnings_of(state: dict[str, Any]) -> list[str]:
    return list((state["segments"][-1] if state["segments"] else {}).get("warnings", []))


def _model_version(model: InstrumentedModel) -> str:
    """Hosted adapters answer without a network call; the local one asks Ollama for the digest."""
    try:
        return model.describe()
    except Exception:
        return model.model_name
