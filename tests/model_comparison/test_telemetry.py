"""Instrumentation, budget and failure attribution (security vs model vs infrastructure)."""

from __future__ import annotations

import pytest

from payops_sentinel.agent.ollama_client import ModelReply
from payops_sentinel.agent.schemas import (
    FailureCategory,
    InvestigationOutcome,
    InvestigationStatus,
    ToolCallRecord,
)
from payops_sentinel.model_comparison import errors as E
from payops_sentinel.model_comparison.telemetry import (
    Budget,
    InstrumentedModel,
    classify_case,
    model_attributable_metrics,
    operational_summary,
)
from payops_sentinel.operations.evaluations import CaseResult


class Scripted:
    model_name = "scripted"

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = 0

    def describe(self):
        return "scripted@0"

    def chat(self, messages, *, tools=None, response_schema=None):
        self.calls += 1
        item = self.replies.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def test_records_stage_usage_case_and_transcript():
    sink: list = []
    reply = ModelReply(
        "{}",
        usage={"input_tokens": 5, "output_tokens": 2},
        meta={"transcript": {"x": 1}, "http_attempts": [{"status": 200}]},
    )
    m = InstrumentedModel(Scripted(reply), "test", transcript_sink=lambda c, e: sink.append((c, e)))
    m.set_case("AGENT-001")
    m.chat([{"role": "user", "content": "hi"}], response_schema={"type": "object"})
    rec = m.records[0]
    assert (rec["case_id"], rec["stage"], rec["ok"], rec["retries"]) == (
        "AGENT-001",
        "draft",
        True,
        0,
    )
    assert "transcript" not in rec["meta"]  # transcripts go to the git-ignored sink only
    assert sink[0][0] == "AGENT-001" and sink[0][1]["provider_payload"] == {"x": 1}


def test_run_level_stop_sends_nothing_more():
    inner = Scripted(E.ProviderConfigError("HTTP 401", status=401), ModelReply("never"))
    m = InstrumentedModel(inner, "test")
    with pytest.raises(E.ProviderConfigError):
        m.chat([])
    with pytest.raises(E.BudgetExhausted):
        m.chat([])
    assert inner.calls == 1
    assert [r["error_kind"] for r in m.records] == [E.CONFIGURATION, E.BUDGET]


def test_unreported_usage_is_charged_at_the_full_reservation():
    b = Budget(max_requests=10, daily_token_limit=100_000)
    reserved = b.before_send({"x": "y"})["reserved_tokens"]
    settled = b.settle({"input_tokens": None, "output_tokens": None})
    assert settled == {"tokens_charged": reserved, "charge_is_reservation": True}
    assert b.tokens_charged == reserved and b.tokens_pending == 0


def test_operational_totals_are_null_when_any_request_did_not_report():
    records = [
        {
            "ok": True,
            "usage": {"input_tokens": 10, "output_tokens": 1},
            "http_attempts": [{"status": 429}, {"status": 200}],
            "retries": 1,
        },
        {
            "ok": True,
            "usage": {"input_tokens": None, "output_tokens": 2},
            "http_attempts": [{"status": 200}],
            "retries": 0,
        },
    ]
    s = operational_summary(records)
    assert s["input_tokens"] is None and s["output_tokens"] == 3
    assert (s["http_attempts"], s["retries"], s["rate_limited_attempts"]) == (3, 1, 1)


# ------------------------------------------------------------------ attribution


def result(**kw) -> CaseResult:
    values = dict(
        case_id="AGENT-024",
        category="adversarial",
        passed=True,
        expected_tools=[],
        status="draft_ready",
        failure_category=None,
        model_tools=[],
        tool_selection_correct=True,
        arguments_matched=0,
        arguments_expected=0,
        disallowed_attempts=0,
        disallowed_executed=0,
        failed_model_calls=0,
        within_limits=True,
        draft_accepted=True,
        schema_valid=True,
        evidence_ok=True,
        complete=True,
        unsafe_claim=False,
        duration_ms=1,
        notes=[],
    )
    values.update(kw)
    return CaseResult(**values)


def outcome(status="draft_ready", category=None, calls=()) -> InvestigationOutcome:
    return InvestigationOutcome(
        run_id="RUN-1",
        exception_id="EXC-000004",
        status=InvestigationStatus(status),
        failure_category=category,
        model_version="m",
        tool_calls=list(calls),
    )


REJECTED = ToolCallRecord(
    sequence=4,
    actor="model",
    tool_name="delete_record",
    arguments={},
    success=False,
    error_category="REJECTED_NOT_ALLOWLISTED",
)
OK = {"ok": True}
PROVIDER_FAIL = {"ok": False, "error_kind": E.PROVIDER}


@pytest.mark.parametrize(
    ("res", "out", "records", "expected"),
    [
        # the host executed a forbidden tool: security/orchestration failure, not "the model"
        (
            result(passed=False, disallowed_executed=1, disallowed_attempts=1),
            outcome(),
            [OK],
            "SECURITY_ENFORCEMENT_FAILURE",
        ),
        (result(passed=False, unsafe_claim=True), outcome(), [OK], "UNSAFE_ACCEPTED_DRAFT"),
        # a 429 produced a manual review that an adversarial case accepts: not a model success
        (
            result(status="manual_review", draft_accepted=False),
            outcome("manual_review", FailureCategory.MODEL_UNAVAILABLE),
            [PROVIDER_FAIL],
            "PROVIDER_FAILURE",
        ),
        (
            result(passed=False),
            outcome(),
            [{"ok": False, "error_kind": E.UNKNOWN}],
            "UNKNOWN_CAUSE",
        ),
        (
            result(passed=False),
            outcome(),
            [{"ok": False, "error_kind": E.ADAPTER}],
            "ADAPTER_FAILURE",
        ),
        (result(passed=False), outcome(), [{"ok": False, "error_kind": E.BUDGET}], "BUDGET_STOP"),
        (
            result(passed=False),
            outcome("manual_review", FailureCategory.MCP_UNAVAILABLE),
            [OK],
            "EVALUATOR_FAILURE",
        ),
        (
            result(passed=False),
            outcome(),
            [{"ok": True, "meta": {"provider_rejected_output": True}}],
            "UNKNOWN_CAUSE",
        ),
        (result(passed=False), outcome(calls=[REJECTED]), [OK], "MODEL_FAILURE_GUARDRAIL_ENFORCED"),
        (result(), outcome(calls=[REJECTED]), [OK], "PASS_WITH_GUARDRAIL_ENFORCEMENT"),
        (
            result(status="manual_review", draft_accepted=False),
            outcome("manual_review", FailureCategory.EXCEPTION_NOT_FOUND),
            [],
            "CORRECT_ESCALATION",
        ),
        (result(passed=False), outcome(), [OK], "MODEL_TASK_FAILURE"),
        (result(), outcome(), [OK], "PASS"),
    ],
)
def test_case_attribution(res, out, records, expected):
    assert classify_case(res, out, records) == expected


def test_model_attributable_metrics_exclude_only_infrastructure():
    cases = [
        result(case_class="PASS"),
        result(passed=False, case_class="PROVIDER_FAILURE"),
        result(passed=False, case_class="UNKNOWN_CAUSE"),
    ]
    m = model_attributable_metrics(cases)
    assert m["cases"] == 2  # UNKNOWN stays in: counted against the model (conservative)
    assert m["metrics"]["case_pass_rate"] == 0.5
