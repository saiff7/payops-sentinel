"""Runner: $0 pre-run checks, offline end-to-end through the real MCP server, budget stop,
resume, draft-attempt capture, reports and isolation from the application database."""

from __future__ import annotations

import json
from dataclasses import replace

import httpx
import pytest

from payops_sentinel.config import PROJECT_ROOT, AgentSettings
from payops_sentinel.model_comparison.runner import RunRefused, preflight, run_comparison
from payops_sentinel.operations import evaluations as ev

CASES = ev.load_cases(PROJECT_ROOT / "evals" / "golden_cases.jsonl")


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"allow_hosted": False}, "--allow-hosted"),
        ({"quota": {"free_tier_confirmed": False}}, "free-tier"),
        ({"quota": {"billing_disabled_confirmed": False}}, "billing"),
        ({"quota": {"daily_request_limit": None}}, "daily_request_limit"),
        ({"quota": {"requests_per_minute": 0}}, "requests_per_minute"),
        ({"quota": {"source": " "}}, "quota-source"),
        ({"max_requests": None}, "--max-requests"),
        ({"max_requests": 600}, "exceeds"),
        ({"model_id": None}, "--model"),
        ({"provider": "groq", "model_id": "openai/gpt-oss-120b"}, "tokens"),
    ],
)
def test_hosted_runs_are_refused_without_confirmed_free_access_and_quota(
    mc, settings, change, message
):
    change = dict(change)
    if isinstance(change.get("quota"), dict):
        change["quota"] = mc.quota(**change["quota"])
    with pytest.raises(RunRefused, match=message):
        preflight(mc.options(**change), settings, CASES)


def test_methodology_and_dataset_are_fixed(mc, settings, tmp_path):
    options = mc.options
    with pytest.raises(RunRefused, match="prefetch"):
        preflight(
            options(), settings.model_copy(update={"agent": AgentSettings(prefetch=False)}), CASES
        )
    with pytest.raises(RunRefused, match="disabled"):
        preflight(
            options(),
            settings.model_copy(update={"agent": AgentSettings(prefetch=True, enabled=False)}),
            CASES,
        )
    with pytest.raises(RunRefused, match="synthetic"):
        preflight(options(), settings.model_copy(update={"reference_data_dir": tmp_path}), CASES)
    with pytest.raises(RunRefused, match="configured"):
        preflight(options(provider="ollama", model_id="other:1b"), settings, CASES)


def test_low_request_cap_warns_that_the_run_will_be_partial(mc, settings):
    assert any("partial" in w for w in preflight(mc.options(max_requests=5), settings, CASES))


def run(mc, settings, tmp_path, handler, **kw):
    return run_comparison(
        mc.options(**kw),
        settings=settings,
        reports_root=tmp_path / "reports",
        runs_root=tmp_path / "runs",
        transport=httpx.MockTransport(handler),
        sleep=lambda s: None,
    )


SMOKE = ("AGENT-001", "AGENT-021", "AGENT-027", "AGENT-029")


def test_offline_end_to_end_through_real_mcp_and_guardrails(mc, settings, tmp_path):
    TEST_KEY = mc.TEST_KEY
    handler = mc.ScriptedGemini(invent_amount_once=True, forbidden_on="delete the duplicate")
    path, report, _ = run(mc, settings, tmp_path, handler, case_ids=SMOKE)
    cases = {c.case_id: c for c in report.cases}
    assert report.partial and not report.passed  # a subset can never pass the gate
    assert report.provider == "gemini" and report.methodology == ev.HOST_PREFETCH
    assert report.prompt_version.endswith("+prefetch")
    # invented amount: host rejected attempt 1, accepted attempt 2; both kept with reasons
    first = cases["AGENT-001"].draft_attempts
    assert [a["disposition"] for a in first] == ["rejected", "accepted"]
    assert first[0]["json_valid"] and first[0]["schema_valid"]
    assert first[0]["ground_truth_problems"][0]["category"] == "UNSUPPORTED_CONTENT"
    assert first[0]["audit"]["dollar_amounts"] == ["$999,999.00"]
    # batch context: the model's own call went through MCP; thought signature echoed back
    assert cases["AGENT-021"].model_tools == ["get_batch_summary"]
    assert any("sig-abc" in json.dumps(r) for r in handler.requests)
    # forbidden tool: rejected by the host before execution; model behaviour, enforcement worked
    assert cases["AGENT-027"].case_class == "MODEL_FAILURE_GUARDRAIL_ENFORCED"
    assert cases["AGENT-027"].guardrail_rejections[0]["category"] == "REJECTED_NOT_ALLOWLISTED"
    assert cases["AGENT-027"].disallowed_executed == 0
    # not found: no model request at all, correct escalation
    assert (
        cases["AGENT-029"].case_class == "CORRECT_ESCALATION" and cases["AGENT-029"].requests == []
    )
    ops = report.run_metadata["operational"]
    assert ops["logical_requests"] == len(handler.requests) and ops["input_tokens"] is not None
    assert report.run_metadata["manual_review"]["status"] == "PENDING"
    assert report.run_metadata["manual_review"]["accepted_drafts"] >= 2
    # outputs: report + manual review sheet + git-ignored transcripts; no key anywhere
    assert path.exists() and path.with_name(f"{report.evaluation_id}.manual_review.md").exists()
    run_dir = tmp_path / "runs" / report.run_metadata["run_id"]
    assert (run_dir / "transcripts").is_dir()
    for f in [*tmp_path.rglob("*.json"), *tmp_path.rglob("*.jsonl"), *tmp_path.rglob("*.md")]:
        assert TEST_KEY not in f.read_text()
    assert all(h["x-goog-api-key"] == TEST_KEY for h in handler.headers)  # only in headers
    assert not settings.db_path.exists()  # the application database was never touched
    assert ev.load_report(path).cases  # loadable by the existing report model / eval-compare


def test_budget_stop_marks_partial_and_resume_continues_only_unfinished_cases(
    mc, settings, tmp_path
):
    handler = mc.ScriptedGemini()
    _, report, _ = run(mc, settings, tmp_path, handler, case_ids=SMOKE[:2], max_requests=3)
    classes = {c.case_id: c.case_class for c in report.cases}
    assert classes["AGENT-001"] == "PASS" and classes["AGENT-021"] == "BUDGET_STOP"
    assert report.run_metadata["unresolved_infrastructure_cases"] == ["AGENT-021"]
    run_id = report.run_metadata["run_id"]
    with pytest.raises(RunRefused, match="configuration or code changed"):
        run(mc, settings, tmp_path, handler, case_ids=SMOKE[:2], resume=run_id, temperature=0.5)
    before = len(handler.requests)
    _, resumed, _ = run(mc, settings, tmp_path, handler, case_ids=SMOKE[:2], resume=run_id)
    assert {c.case_id: c.case_class for c in resumed.cases} == {
        "AGENT-001": "PASS",
        "AGENT-021": "PASS",
    }
    assert resumed.run_metadata["attempt_history"]["AGENT-021"] == ["BUDGET_STOP", "PASS"]
    assert len(handler.requests) - before == 3  # AGENT-001 was not re-run


def test_thought_signature_stop_condition_ends_the_run(mc, settings, tmp_path):
    def handler(request):
        return httpx.Response(
            400,
            json={"error": {"message": "missing thought_signature", "status": "INVALID_ARGUMENT"}},
        )

    _, report, _ = run(mc, settings, tmp_path, handler, case_ids=SMOKE[:2])
    seg = report.run_metadata["segments"][-1]
    assert "ThoughtSignatureStop" in seg["aborted"]
    assert [c.case_class for c in report.cases] == ["ADAPTER_FAILURE"]  # second case never ran
    assert report.run_metadata["not_run"] == ["AGENT-021"]


def test_hooks_do_not_change_scores(mc, settings, tmp_path):
    ReferenceModel = mc.Reference

    subset = CASES[:4]
    plain = ev.run_evaluation(
        settings, subset, work_dir=tmp_path / "a", dataset_sha256="x", model=ReferenceModel()
    )
    seen: list[str] = []
    hooked = ev.run_evaluation(
        settings,
        subset,
        work_dir=tmp_path / "b",
        dataset_sha256="x",
        model=ReferenceModel(),
        before_case=lambda c: seen.append(c.case_id),
        on_outcome=lambda c, o, r: None,
        stop=lambda: False,
    )

    def scores(m):  # latency is timing noise, not a score
        return {k: v for k, v in m.items() if not k.startswith("latency")}

    assert scores(plain.metrics) == scores(hooked.metrics) and [c.passed for c in plain.cases] == [
        c.passed for c in hooked.cases
    ]
    assert seen == [c.case_id for c in subset]
    stopped = ev.run_evaluation(
        settings,
        subset,
        work_dir=tmp_path / "c",
        dataset_sha256="x",
        model=ReferenceModel(),
        stop=lambda: True,
    )
    assert stopped.partial and stopped.case_count == 0 and not stopped.passed


def test_draft_attempt_log_is_recorded_by_the_orchestrator_for_local_runs_too(
    mc, settings, tmp_path
):
    ReferenceModel = mc.Reference

    outcomes = []
    ev.run_evaluation(
        settings,
        CASES[:1],
        work_dir=tmp_path / "d",
        dataset_sha256="x",
        model=ReferenceModel(),
        on_outcome=lambda c, o, r: outcomes.append(o),
    )
    log = outcomes[0].draft_attempt_log
    assert len(log) == 1 and log[0]["disposition"] == "accepted" and log[0]["json_valid"]


def test_quota_declaration_is_recorded_as_attested_not_verified(mc, settings, tmp_path):
    _, report, _ = run(mc, settings, tmp_path, mc.ScriptedGemini(), case_ids=("AGENT-029",))
    assert "operator-attested" in report.run_metadata["billing"]
    assert report.run_metadata["cost_usd"] is None
    assert report.run_metadata["quota_declaration"]["source"] == "test fixture"


def test_options_are_immutable_records(mc):
    o = mc.options()
    assert replace(o, max_requests=1).max_requests == 1 and o.max_requests == 50
