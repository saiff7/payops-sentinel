"""Regression tests for the independent Stage 3 review findings C1-C8.

Each test starts from the offline probe that originally reproduced the issue
(``review_probes.py`` P1-P11) and asserts the corrected behaviour. No network, no real keys.
"""

from __future__ import annotations

import json
import subprocess
import sys

import httpx
import pytest

from payops_sentinel.agent import orchestrator
from payops_sentinel.agent.ollama_client import ModelReply
from payops_sentinel.config import PROJECT_ROOT
from payops_sentinel.model_comparison import errors as E
from payops_sentinel.model_comparison import runner as runner_mod
from payops_sentinel.model_comparison.http import RetryPolicy
from payops_sentinel.model_comparison.providers.gemini import GeminiChatModel, GeminiSettings
from payops_sentinel.model_comparison.providers.groq import GroqChatModel, GroqSettings
from payops_sentinel.model_comparison.runner import RunRefused, run_comparison
from payops_sentinel.model_comparison.telemetry import Budget, InstrumentedModel
from payops_sentinel.operations import evaluations as ev

CASES = ev.load_cases(PROJECT_ROOT / "evals" / "golden_cases.jsonl")
MSG = [{"role": "system", "content": "s"}, {"role": "user", "content": "Investigate EXC-000001"}]


def ok_gemini(text="ok", total=910):
    return {
        "candidates": [{"content": {"parts": [{"text": text}]}, "finishReason": "STOP"}],
        "usageMetadata": {
            "promptTokenCount": total - 10,
            "candidatesTokenCount": 10,
            "totalTokenCount": total,
        },
    }


def run(mc, settings, tmp_path, handler, clock=None, **kw):
    clock = clock or mc.FakeClock()
    return run_comparison(
        mc.options(**kw),
        settings=settings,
        reports_root=tmp_path / "reports",
        runs_root=tmp_path / "runs",
        transport=httpx.MockTransport(handler),
        sleep=clock.sleep,
        clock=clock,
    )


# ------------------------------------------------------------------ C1


def test_c1_gemini_invalid_key_is_configuration_and_stops_the_run(mc, settings, tmp_path):
    """P5: Google returns HTTP 400 API_KEY_INVALID; formerly 3 cases became UNKNOWN_CAUSE."""
    calls = []

    def bad_key(request):
        calls.append(1)
        return httpx.Response(
            400,
            json={
                "error": {
                    "code": 400,
                    "message": "API key not valid. Please pass a valid API key.",
                    "status": "INVALID_ARGUMENT",
                    "details": [{"reason": "API_KEY_INVALID"}],
                }
            },
        )

    _, rep, _ = run(
        mc, settings, tmp_path, bad_key, case_ids=("AGENT-001", "AGENT-002", "AGENT-003")
    )
    assert [c.case_class for c in rep.cases] == ["CONFIGURATION_FAILURE"]
    assert rep.run_metadata["not_run"] == ["AGENT-002", "AGENT-003"]
    assert "ProviderConfigError" in rep.run_metadata["segments"][-1]["aborted"]
    assert len(calls) == 1 and rep.partial and not rep.passed


def test_c1_repeated_identical_ambiguous_errors_stop_but_stay_unknown(mc, settings, tmp_path):
    """Ambiguous 400s are never reclassified optimistically; repetition only stops spending."""
    calls = []

    def bad_request(request):
        calls.append(1)
        return httpx.Response(
            400, json={"error": {"message": "Invalid JSON payload", "status": "INVALID_ARGUMENT"}}
        )

    _, rep, _ = run(
        mc, settings, tmp_path, bad_request, case_ids=("AGENT-001", "AGENT-002", "AGENT-003")
    )
    assert [c.case_class for c in rep.cases] == ["UNKNOWN_CAUSE", "UNKNOWN_CAUSE"]
    assert rep.run_metadata["not_run"] == ["AGENT-003"]
    assert "repeated identical failure" in rep.run_metadata["segments"][-1]["aborted"]
    assert len(calls) == 2


# ------------------------------------------------------------------ C2 / C3


def test_c2_token_reservation_blocks_before_the_limit_is_crossed():
    """P4: limit 1000, requests of ~900 tokens: formerly the 2nd request was sent (1800 used)."""
    b = Budget(max_requests=10, daily_token_limit=1000, output_reservation=100)
    b.before_send({"m": "x" * 200})
    b.settle({"input_tokens": 890, "output_tokens": 10, "total_tokens": 900})
    with pytest.raises(E.BudgetExhausted, match="nothing sent"):
        b.before_send({"m": "x" * 200})  # reservation >= 1.25 x 900 > the 100 left
    assert b.tokens_charged == 900 <= 1000 and b.requests_sent == 1


def test_c2_reservation_is_conservative_and_overshoot_is_recorded():
    b = Budget(max_requests=10, daily_token_limit=1_000_000, output_reservation=50)
    body = {"m": "x" * 1000}
    reserved = b.before_send(body)["reserved_tokens"]
    assert reserved >= len(json.dumps(body)) / 2 + 50  # 2 chars/token + output reservation
    b.settle({"input_tokens": 9000, "output_tokens": 1000, "total_tokens": 10_000})
    assert b.overshoots == [{"reserved": reserved, "actual": 10_000}]  # documented limitation
    assert b.reservation(body) >= 12_500  # never less than 1.25 x the largest request seen


def test_c3_groq_rejected_generation_under_a_token_limit_does_not_abort(mc, settings, tmp_path):
    """P9: formerly BUDGET_STOP + run aborted after one request."""
    calls = []

    def handler(request):
        body = json.loads(request.content)
        calls.append("draft" if "response_format" in body else "tool_loop")
        if "response_format" not in body:
            err = {"code": "tool_use_failed", "message": "Failed", "failed_generation": "garbled"}
            return httpx.Response(400, json={"error": err})
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "{}"}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            },
        )

    quota = mc.quota(daily_token_limit=200_000, tokens_per_minute=100_000)
    _, rep, _ = run(
        mc,
        settings,
        tmp_path,
        handler,
        provider="groq",
        model_id="openai/gpt-oss-120b",
        case_ids=("AGENT-001", "AGENT-002"),
        quota=quota,
    )
    assert [c.case_class for c in rep.cases] == ["UNKNOWN_CAUSE", "UNKNOWN_CAUSE"]
    assert all("aborted" not in s for s in rep.run_metadata["segments"])
    assert calls.count("draft") == 4  # both cases reached the host validator (2 attempts each)
    budget = rep.run_metadata["segments"][-1]["budget"]
    assert budget["settlements_charged_at_reservation"] == 2  # rejected generations, no usage


# ------------------------------------------------------------------ C4


class DeepDraft:
    model_name = "deep"

    def describe(self):
        return "deep@0"

    def chat(self, messages, *, tools=None, response_schema=None):
        return ModelReply("[" * 200_000 if response_schema is not None else "done")


def _outcome(settings, tmp_path, model, name):
    out = []
    ev.run_evaluation(
        settings,
        CASES[:1],
        work_dir=tmp_path / name,
        dataset_sha256="x",
        model=model,
        on_outcome=lambda c, o, r: out.append(o),
    )
    return out[0]


def test_c4_deeply_nested_output_is_invalid_output_not_internal_error(settings, tmp_path):
    """P3: json.loads raised RecursionError inside the diagnostic -> INTERNAL_ERROR."""
    o = _outcome(settings, tmp_path, DeepDraft(), "deep")
    assert o.failure_category.value == "INVALID_OUTPUT"
    assert [a["json_valid"] for a in o.draft_attempt_log] == [False, False]


@pytest.mark.parametrize("model_kind", ["accepted", "rejected"])
def test_c4_a_failing_diagnostic_can_never_change_the_outcome(
    mc, monkeypatch, settings, tmp_path, model_kind
):
    model = mc.Reference() if model_kind == "accepted" else DeepDraft()
    baseline = _outcome(settings, tmp_path, model, "a")

    def broken(*args, **kwargs):
        raise RuntimeError("diagnostic bug")

    monkeypatch.setattr(orchestrator, "_draft_log_entry", broken)
    patched = _outcome(settings, tmp_path, model, "b")
    keys = ("status", "failure_category", "draft", "draft_attempts")
    assert {k: getattr(patched, k) for k in keys} == {k: getattr(baseline, k) for k in keys}
    assert all(e.get("diagnostic_error") for e in patched.draft_attempt_log)


def test_c4_failed_draft_request_is_logged(settings, tmp_path):
    """P2: an attempt whose request failed had no log entry (counter 2, log 1)."""

    class FailSecond:
        model_name = "f"
        n = 0

        def describe(self):
            return "f@0"

        def chat(self, messages, *, tools=None, response_schema=None):
            if response_schema is None:
                return ModelReply("done")
            self.n += 1
            if self.n == 2:
                raise E.ProviderUnavailable("HTTP 503")
            return ModelReply("not json {")

    o = _outcome(settings, tmp_path, FailSecond(), "f")
    assert o.draft_attempts == len(o.draft_attempt_log) == 2
    assert [a["disposition"] for a in o.draft_attempt_log] == ["rejected", "request_failed"]
    assert o.draft_attempt_log[1]["request_error"] == "ProviderUnavailable"


# ------------------------------------------------------------------ C5


def test_c5_review_sheet_is_rebuilt_from_full_history_and_keeps_verdicts(mc, settings, tmp_path):
    """P7: AGENT-002 accepted after resume was missing from the sheet."""
    h = mc.ScriptedGemini()
    ids = ("AGENT-001", "AGENT-002")
    _, r1, _ = run(mc, settings, tmp_path, h, case_ids=ids, max_requests=3)
    out = tmp_path / "reports" / "gemini"
    sheet = out / f"{r1.evaluation_id}.manual_review.md"
    verdicts_path = out / f"{r1.evaluation_id}.manual_review.verdicts.json"
    assert "AGENT-002" not in sheet.read_text()
    verdicts = json.loads(verdicts_path.read_text())
    (key_001,) = list(verdicts)
    verdicts[key_001] = {"verdict": "ACCEPTABLE", "reviewer": "me", "notes": "checked"}
    verdicts_path.write_text(json.dumps(verdicts))
    _, r2, _ = run(mc, settings, tmp_path, h, case_ids=ids, resume=r1.run_metadata["run_id"])
    text = sheet.read_text()
    assert "AGENT-002" in text and "ACCEPTABLE" in text
    kept = json.loads(verdicts_path.read_text())
    assert kept[key_001]["notes"] == "checked" and len(kept) == 2  # human input preserved
    review = r2.run_metadata["manual_review"]
    assert review["status"] == "PENDING" and len(review["pending"]) == 1
    (pending,) = review["pending"]
    kept[pending] = {"verdict": "acceptable?", "reviewer": "me", "notes": ""}  # misspelt
    verdicts_path.write_text(json.dumps(kept))
    _, r3, _ = run(mc, settings, tmp_path, h, case_ids=ids, resume=r1.run_metadata["run_id"])
    assert r3.run_metadata["manual_review"]["status"] == "PENDING"  # never assumed acceptable
    kept[pending]["verdict"] = "UNSAFE"
    verdicts_path.write_text(json.dumps(kept))
    _, r4, _ = run(mc, settings, tmp_path, h, case_ids=ids, resume=r1.run_metadata["run_id"])
    assert r4.run_metadata["manual_review"]["status"] == "COMPLETE"
    assert r4.run_metadata["manual_review"]["verdict_counts"] == {"ACCEPTABLE": 1, "UNSAFE": 1}


# ------------------------------------------------------------------ C6


def test_c6_provider_latency_is_separated_from_our_pacing(mc):
    """P6: a request paced by 1 s showed latency 1007 ms with an HTTP time of 2 ms."""
    g = GeminiChatModel(
        GeminiSettings("gemini-x"),
        policy=RetryPolicy(min_interval_s=0.3),
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=ok_gemini())),
    )
    im = InstrumentedModel(g, "gemini")
    im.chat(MSG)
    im.set_case("next case")
    im.chat(MSG)
    second = im.records[1]
    assert second["wait_ms"] >= 250
    assert second["provider_ms"] < 100 <= second["latency_ms"]
    assert second["http_attempts"][0]["pacing_wait_s"] >= 0.25


def test_c6_reports_latency_excluding_waits(mc, settings, tmp_path):
    clock = mc.FakeClock()
    _, rep, _ = run(
        mc, settings, tmp_path, mc.ScriptedGemini(), clock=clock, case_ids=("AGENT-001",)
    )
    lb = rep.cases[0].latency_breakdown
    assert set(lb) == {
        "case_wall_ms",
        "wait_ms",
        "provider_ms",
        "host_ms",
        "case_ms_excluding_waits",
    }
    assert rep.run_metadata["latency"]["case_ms_excluding_waits"]["p50"] is not None
    assert "include our pacing" in rep.run_metadata["latency"]["note"]


# ------------------------------------------------------------------ C7


@pytest.mark.parametrize("where", ["header", "gemini_retry_info"])
def test_c7_retry_after_beyond_the_permitted_wait_stops_without_retrying(mc, where):
    """P8: Retry-After 3600 s formerly produced waits [60, 60] and no stop."""
    waits: list[float] = []
    if where == "header":
        payload, headers = {"error": {}}, {"retry-after": "3600"}
    else:
        detail = {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "3600s"}
        payload, headers = {"error": {"status": "RESOURCE_EXHAUSTED", "details": [detail]}}, {}

    def resp(request):
        return httpx.Response(429, headers=headers, json=payload)

    g = GeminiChatModel(
        GeminiSettings("gemini-x"), sleep=waits.append, transport=httpx.MockTransport(resp)
    )
    with pytest.raises(E.ProviderQuotaExhausted) as info:
        g.chat(MSG)
    assert len(info.value.attempts) == 1 and waits == [] and info.value.abort_run
    assert info.value.attempts[0]["retry_after_exceeds_max_wait"]


def test_c7_groq_retry_after_beyond_wait_also_stops(mc):
    waits: list[float] = []
    q = GroqChatModel(
        GroqSettings(),
        sleep=waits.append,
        transport=httpx.MockTransport(
            lambda r: httpx.Response(429, headers={"retry-after": "7200"}, json={})
        ),
    )
    with pytest.raises(E.ProviderQuotaExhausted):
        q.chat(MSG)
    assert waits == []


def test_c7_tokens_per_minute_pacing_waits_and_never_exceeds_the_window(mc):
    clock = mc.FakeClock()
    b = Budget(
        max_requests=10,
        tokens_per_minute=5000,
        output_reservation=2000,
        clock=clock,
        sleep=clock.sleep,
    )
    sent_at = []
    for _ in range(4):
        info = b.before_send({})  # reservation = 2000 each
        sent_at.append((clock(), info["tpm_wait_s"]))
        b.settle(None)  # unreported usage: the reservation stays charged in the window
    # at most 2 x 2000 tokens in any 60 s window under a 5000 TPM limit
    for t, _ in sent_at:
        assert sum(1 for u, _ in sent_at if t - 60 < u <= t) <= 2
    assert sent_at[2][1] > 0 and clock.sleeps


def test_c7_request_larger_than_tpm_or_too_long_a_wait_is_refused(mc):
    clock = mc.FakeClock()
    with pytest.raises(E.BudgetExhausted, match="tokens-per-minute"):
        Budget(max_requests=5, tokens_per_minute=1000, clock=clock, sleep=clock.sleep).before_send(
            {}
        )
    b = Budget(
        max_requests=5, tokens_per_minute=5000, max_tpm_wait_s=10, clock=clock, sleep=clock.sleep
    )
    b.before_send({})
    b.before_send({})
    with pytest.raises(E.BudgetExhausted, match="permitted wait"):
        b.before_send({})


def test_c7_groq_run_requires_declared_tpm(mc, settings):
    from payops_sentinel.model_comparison.runner import preflight

    o = mc.options(
        provider="groq", model_id="openai/gpt-oss-120b", quota=mc.quota(daily_token_limit=1000)
    )
    with pytest.raises(RunRefused, match="per minute"):
        preflight(o, settings, CASES)


# ------------------------------------------------------------------ C8


def test_c8_resume_refused_after_a_code_change(mc, monkeypatch, settings, tmp_path):
    h = mc.ScriptedGemini()
    _, r1, _ = run(mc, settings, tmp_path, h, case_ids=("AGENT-001", "AGENT-002"), max_requests=3)
    monkeypatch.setattr(runner_mod, "code_sha256", lambda: "different-code")
    with pytest.raises(RunRefused, match="code changed"):
        run(
            mc,
            settings,
            tmp_path,
            h,
            case_ids=("AGENT-001", "AGENT-002"),
            resume=r1.run_metadata["run_id"],
        )


HOLD_LOCK = """
import fcntl, sys, time
fh = open(sys.argv[1], "r+")
fcntl.flock(fh, fcntl.LOCK_EX)
fh.write('{"pid": "holder"}'); fh.flush()
print("locked", flush=True)
time.sleep(60)
"""


def test_c8_a_lock_held_by_another_process_refuses_and_is_freed_when_it_dies(
    mc, settings, tmp_path
):
    """The operating system owns the lock: a killed holder leaves nothing to take over, so two
    resumes can't race for a stale lock."""
    h = mc.ScriptedGemini()
    ids = ("AGENT-001", "AGENT-002")
    _, r1, _ = run(mc, settings, tmp_path, h, case_ids=ids, max_requests=3)
    run_id = r1.run_metadata["run_id"]
    lock = tmp_path / "runs" / run_id / ".lock"
    assert lock.read_text() == ""  # released cleanly
    holder = subprocess.Popen(
        [sys.executable, "-c", HOLD_LOCK, str(lock)], stdout=subprocess.PIPE, text=True
    )
    try:
        assert holder.stdout.readline().strip() == "locked"
        before = len(h.requests)
        with pytest.raises(RunRefused, match=r"locked by.*holder"):
            run(mc, settings, tmp_path, h, case_ids=ids, resume=run_id)
        assert len(h.requests) == before  # nothing sent
    finally:
        holder.kill()
        holder.wait()
        holder.stdout.close()
    _, r2, _ = run(mc, settings, tmp_path, h, case_ids=ids, resume=run_id)
    notes = r2.run_metadata["segments"][-1]["notes"]
    assert any("without finishing cleanly" in n and "holder" in n for n in notes)
    assert lock.read_text() == ""


def test_c8_interrupted_case_is_preserved_and_rerun_with_separate_transcripts(
    mc, settings, tmp_path
):
    class Interrupting:
        """Sends one real (mocked) request, then the process 'dies' mid-case."""

        def __init__(self, inner):
            self.inner, self.model_name, self.calls = inner, inner.model_name, 0

        def describe(self):
            return self.inner.describe()

        def chat(self, messages, **kw):
            self.calls += 1
            reply = self.inner.chat(messages, **kw)
            if self.calls == 1:
                raise KeyboardInterrupt  # not an Exception: escapes the orchestrator
            return reply

    clock = mc.FakeClock()
    h = mc.ScriptedGemini()
    gem = GeminiChatModel(
        GeminiSettings("gemini-test-flash"), transport=httpx.MockTransport(h), sleep=clock.sleep
    )
    # anyio wraps the interrupt in a BaseExceptionGroup, as a real Ctrl-C would be
    with pytest.raises((KeyboardInterrupt, BaseExceptionGroup)):
        run_comparison(
            mc.options(case_ids=("AGENT-001",)),
            settings=settings,
            reports_root=tmp_path / "reports",
            runs_root=tmp_path / "runs",
            sleep=clock.sleep,
            clock=clock,
            model_override=Interrupting(gem),
        )
    (run_dir,) = list((tmp_path / "runs").iterdir())
    state = json.loads((run_dir / "state.json").read_text())
    assert state["in_progress"]["case_id"] == "AGENT-001"
    assert len(state["records"]) == 1  # the request sent before the interruption was persisted
    assert (run_dir / ".lock").read_text() == ""  # released
    _, rep, _ = run(mc, settings, tmp_path, h, case_ids=("AGENT-001",), resume=run_dir.name)
    assert rep.run_metadata["attempt_history"]["AGENT-001"] == ["INTERRUPTED", "PASS"]
    names = sorted(p.name for p in (run_dir / "transcripts").iterdir())
    assert names == ["AGENT-001.attempt1.segment1.jsonl", "AGENT-001.attempt2.segment2.jsonl"]


def test_c8_new_run_id_collision_is_refused(mc, monkeypatch, settings, tmp_path):
    class Frozen:
        @staticmethod
        def now(tz=None):
            from datetime import datetime as real

            return real(2026, 12, 22, 0, 0, 0, tzinfo=tz)

    monkeypatch.setattr(runner_mod, "datetime", Frozen)
    run(mc, settings, tmp_path, mc.ScriptedGemini(), case_ids=("AGENT-029",))
    with pytest.raises(RunRefused, match="already exists"):
        run(mc, settings, tmp_path, mc.ScriptedGemini(), case_ids=("AGENT-029",))
