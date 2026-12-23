"""Opt-in Gemini placeholder signature, and the six concerns from the final pre-smoke review.

``StrictGemini`` enforces the rule Google documents (the first function call of every step in the
current turn needs a signature) and answers with the error text the real API returned on
2026-12-22. Offline: mocked HTTP, fake keys, real MCP server.
"""

from __future__ import annotations

import json
import re

import httpx
import pytest

from payops_sentinel.model_comparison import draft_audit
from payops_sentinel.model_comparison import errors as E
from payops_sentinel.model_comparison import runner as runner_mod
from payops_sentinel.model_comparison.providers.gemini import (
    PLACEHOLDER_SIGNATURE,
    GeminiChatModel,
    GeminiSettings,
)
from payops_sentinel.model_comparison.runner import RunRefused, preflight, run_comparison
from payops_sentinel.model_comparison.telemetry import Budget, InstrumentedModel
from payops_sentinel.operations import evaluations as ev

REAL_ERROR = (
    "Function call is missing a thought_signature in functionCall parts. This is required for "
    "tools to work correctly, and missing thought_signature may lead to degraded model performance."
)
DETAILS = {"name": "get_exception_details", "arguments": {"exception_id": "EXC-000001"}}
EVIDENCE = {"name": "get_exception_evidence", "arguments": {"exception_id": "EXC-000001"}}


def prefetched(user="Investigate EXC-000001"):
    return [
        {"role": "system", "content": "rules"},
        {"role": "user", "content": user},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"function": DETAILS}, {"function": EVIDENCE}],
        },
        {"role": "tool", "tool_name": DETAILS["name"], "content": "{}"},
        {"role": "tool", "tool_name": EVIDENCE["name"], "content": "{}"},
    ]


def call_parts(body):
    """Function-call parts per model turn: [[(name, signature or None), ...], ...]"""
    return [
        [(p["functionCall"]["name"], p.get("thoughtSignature")) for p in c["parts"]]
        for c in body["contents"]
        if any("functionCall" in p for p in c["parts"])
    ]


def strict(inner):
    """Google's documented rules around ``inner``'s scripted replies. Every call the server makes
    gets a new id, and the first call of a step a new signature. A request is refused unless

    - each step's results follow it directly, one per call, in order, with the call's own id;
    - a call with an id is exactly the call the server made (arguments and signature included);
    - a call without an id is host-injected, so it is only accepted as the first step;
    - in the current turn, the first call of each step is signed (a server signature or Google's
      placeholder). Previous turns are not checked for signatures.

    Not documented, so not modelled: whether the real API refuses missing ids, consecutive user
    messages or history calls without declared tools."""
    issued: dict[str, dict] = {}

    def refuse(body, message):
        inner.requests.append(body)
        error = {"message": message, "status": "INVALID_ARGUMENT"}
        return httpx.Response(400, json={"error": error})

    def handler(request):
        body = json.loads(request.content)
        contents = body["contents"]
        turn = max(
            i
            for i, c in enumerate(contents)
            if c["role"] == "user" and any("text" in p for p in c["parts"])
        )
        steps = 0
        for i, c in enumerate(contents):
            calls = [p for p in c["parts"] if "functionCall" in p]
            if not calls:
                continue
            steps += 1
            answers = [p.get("functionResponse", {}) for p in contents[i + 1]["parts"]]
            made = [p["functionCall"] for p in calls]
            if [(f["name"], f.get("id")) for f in made] != [
                (a.get("name"), a.get("id")) for a in answers
            ]:
                return refuse(body, "function responses do not match the function calls")
            for p in calls:
                call_id = p["functionCall"].get("id")
                if call_id is None and steps > 1:
                    return refuse(body, "a function call made by the model lost its id")
                if call_id is not None and issued.get(call_id) != p:
                    return refuse(body, "function call does not match the one the model made")
            if i > turn and not calls[0].get("thoughtSignature"):
                return refuse(body, REAL_ERROR)
        response = inner(request)
        data = response.json()
        first = True
        for p in data["candidates"][0]["content"]["parts"]:
            if "functionCall" in p:
                p["functionCall"]["id"] = f"fc-{len(issued) + 1}"
                p.pop("thoughtSignature", None)
                if first:
                    p["thoughtSignature"] = f"issued-{len(issued) + 1}"
                    first = False
                issued[p["functionCall"]["id"]] = p
        return httpx.Response(200, json=data)

    return handler


def run(mc, settings, tmp_path, handler, **kw):
    clock = mc.FakeClock()
    return run_comparison(
        mc.options(**kw),
        settings=settings,
        reports_root=tmp_path / "reports",
        runs_root=tmp_path / "runs",
        transport=httpx.MockTransport(handler),
        sleep=clock.sleep,
        clock=clock,
    )


def adapter(replies, **settings):
    replies = iter(replies)
    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content))
        parts = next(replies)
        candidate = {"content": {"parts": parts}, "finishReason": "STOP"}
        return httpx.Response(200, json={"candidates": [candidate]})

    model = GeminiChatModel(
        GeminiSettings("gemini-x", **settings),
        api_key="fake",
        transport=httpx.MockTransport(handler),
    )
    return model, bodies


# ------------------------------------------------------------------ the placeholder setting


def test_default_still_stops_on_a_missing_signature(mc, settings, tmp_path):
    h = mc.ScriptedGemini()
    _, rep, _ = run(mc, settings, tmp_path, strict(h), case_ids=("AGENT-001", "AGENT-021"))
    assert GeminiSettings("gemini-x").unsigned_prefetch_calls == "stop"
    assert "ThoughtSignatureStop" in rep.run_metadata["segments"][-1]["aborted"]
    assert len(h.requests) == 1 and rep.run_metadata["not_run"] == ["AGENT-021"]
    assert PLACEHOLDER_SIGNATURE not in json.dumps(h.requests)
    assert rep.run_metadata["comparability"]["status"] == "unadjusted"
    assert rep.methodology == ev.HOST_PREFETCH


def test_placeholder_signs_only_the_prefetched_step_and_labels_the_report(mc, settings, tmp_path):
    h = mc.ScriptedGemini()
    path, rep, _ = run(
        mc,
        settings,
        tmp_path,
        strict(h),
        case_ids=("AGENT-001", "AGENT-021"),
        gemini_unsigned_prefetch_calls="placeholder",
    )
    assert {c.case_class for c in rep.cases} == {"PASS"}
    signed = 0
    for body in h.requests:
        steps = call_parts(body)
        draft = "responseJsonSchema" in body["generationConfig"]
        # the first host-prefetched call, and only while Google validates that turn
        assert steps[0][0][1] == (None if draft else PLACEHOLDER_SIGNATURE)
        signed += not draft
        assert all(sig is None for _, sig in steps[0][1:])  # parallel calls: none, as Google does
        for own_step in steps[1:]:  # Gemini's own call keeps Gemini's own signature, drafts too
            assert own_step == [("get_batch_summary", "issued-1")]
    assert any(len(call_parts(b)) == 2 for b in h.requests)  # the own-call branch really ran
    meta = rep.run_metadata
    assert meta["comparability"]["status"] == "compatibility-adjusted"
    assert "last resort" in meta["comparability"]["provider_warning"]
    assert "not directly equivalent" in meta["comparability"]["interpretation"]
    assert meta["generation"]["unsigned_prefetch_calls"] == "placeholder"
    assert meta["operational"]["placeholder_signatures_sent"] == signed == 3
    assert "not draft requests" in meta["comparability"]["applies_to"]
    sheet = path.with_name(f"{rep.evaluation_id}.manual_review.md").read_text()
    assert "COMPATIBILITY-ADJUSTED" in sheet and "last resort" in sheet


def test_eval_compare_flags_an_adjusted_run_against_an_unadjusted_one(mc, settings, tmp_path):
    reports = [
        run(
            mc,
            settings,
            tmp_path / v,
            mc.ScriptedGemini(),
            case_ids=("AGENT-001",),
            gemini_unsigned_prefetch_calls=v,
        )[1]
        for v in ("stop", "placeholder")
    ]
    assert ev.compare_reports(*reports).methodology_changed


def test_a_genuine_gemini_call_without_a_signature_is_never_given_the_placeholder():
    own = [{"functionCall": {"name": "get_batch_summary", "args": {}}}]  # no signature returned
    model, bodies = adapter([own, [{"text": "ok"}]], unsigned_prefetch_calls="placeholder")
    messages = prefetched()
    model.chat(messages)
    messages += [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"function": {"name": "get_batch_summary", "arguments": {}}}],
        },
        {"role": "tool", "tool_name": "get_batch_summary", "content": "{}"},
    ]
    model.chat(messages)
    assert call_parts(bodies[1])[1] == [("get_batch_summary", None)]  # the API would stop the run


@pytest.mark.parametrize("mode", ["stop", "placeholder"])
def test_a_host_call_never_receives_geminis_signature_for_an_identical_call(mode):
    """Matching by name and arguments gave the prefetched call Gemini's own signature."""
    repeat = [
        {
            "functionCall": {"name": DETAILS["name"], "args": DETAILS["arguments"]},
            "thoughtSignature": "gemini-own",
        }
    ]
    model, bodies = adapter([repeat, [{"text": "ok"}]], unsigned_prefetch_calls=mode)
    messages = prefetched()
    model.chat(messages)
    messages += [
        {"role": "assistant", "content": "", "tool_calls": [{"function": DETAILS}]},
        {"role": "tool", "tool_name": DETAILS["name"], "content": "{}"},
    ]
    model.chat(messages)
    host, own = call_parts(bodies[1])
    assert host[0][1] == (PLACEHOLDER_SIGNATURE if mode == "placeholder" else None)
    assert own == [(DETAILS["name"], "gemini-own")]


def test_signatures_do_not_carry_over_to_the_next_conversation():
    own = [{"functionCall": {"name": "x", "args": {}}, "thoughtSignature": "old"}]
    model, bodies = adapter([own, [{"text": "ok"}]])
    model.chat(prefetched()[:2])  # Gemini's call would become message 2
    model.start_conversation()
    model.chat(prefetched("Investigate EXC-000002"))  # message 2 is a host call here
    assert all(sig is None for step in call_parts(bodies[1]) for _, sig in step)


def test_placeholder_setting_is_validated_and_gemini_only(mc, settings):
    with pytest.raises(ValueError, match="unsigned_prefetch_calls"):
        GeminiSettings("gemini-x", unsigned_prefetch_calls="auto")
    options = mc.options(
        provider="ollama", model_id=None, gemini_unsigned_prefetch_calls="placeholder"
    )
    with pytest.raises(RunRefused, match="Gemini only"):
        preflight(options, settings, [])


def test_a_run_cannot_be_resumed_with_a_different_placeholder_setting(mc, settings, tmp_path):
    ids = ("AGENT-001", "AGENT-002")
    _, r, _ = run(mc, settings, tmp_path, mc.ScriptedGemini(), case_ids=ids, max_requests=3)
    with pytest.raises(RunRefused, match="configuration or code changed"):
        run(
            mc,
            settings,
            tmp_path,
            mc.ScriptedGemini(),
            case_ids=ids,
            resume=r.run_metadata["run_id"],
            gemini_unsigned_prefetch_calls="placeholder",
        )


# ------------------------------------------------------------------ concern 1: Groq rejections


class RejectingGroq:
    """Groq double that refuses a generation (HTTP 400 + failed_generation) in one stage."""

    def __init__(self, stage, garbage=False):
        self.stage, self.garbage = stage, garbage

    def __call__(self, request):
        body = json.loads(request.content)
        stage = "draft" if "response_format" in body else "tool_loop"
        text = "I have the evidence."
        if stage == "draft":
            tools = [json.loads(m["content"]) for m in body["messages"] if m["role"] == "tool"]
            details = next(t for t in tools if "evidence_ids" in t)
            text = json.dumps(
                {
                    "exception_id": details["exception_id"],
                    "investigation_summary": "The engine flagged this record for review.",
                    "evidence_ids": details["evidence_ids"][:2],
                    "reasoning_summary": "The cited evidence supports the finding.",
                    "proposed_next_step": "REQUEST_CLARIFICATION",
                    "email_subject": "Payroll record requiring review",
                    "email_body": f"Hello, please verify the record for {details['employee_ref']} "
                    "and provide clarification. Thank you.",
                    "limitations": [],
                    "requires_human_review": True,
                }
            )
        if stage == self.stage:
            generation = "garbled" if self.garbage else text
            error = {
                "code": "rejected_code",
                "message": "no match",
                "failed_generation": generation,
            }
            return httpx.Response(400, json={"error": error})
        usage = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
        return httpx.Response(
            200, json={"choices": [{"message": {"content": text}}], "usage": usage}
        )


def groq(mc, settings, tmp_path, handler, case="AGENT-001"):
    return run(
        mc,
        settings,
        tmp_path,
        handler,
        provider="groq",
        model_id="openai/gpt-oss-120b",
        case_ids=(case,),
        quota=mc.quota(daily_token_limit=500_000, tokens_per_minute=100_000),
    )


@pytest.mark.parametrize("stage", ["tool_loop", "draft"])
def test_a_provider_rejection_in_a_passing_case_is_visible(mc, settings, tmp_path, stage):
    path, rep, _ = groq(mc, settings, tmp_path, RejectingGroq(stage))
    case = rep.cases[0]
    assert case.passed and case.case_class == "PASS_WITH_PROVIDER_REJECTION"
    assert rep.run_metadata["provider_rejections"] == {
        "requests": 1,
        "by_stage": {stage: 1},
        "cases": ["AGENT-001"],
    }
    rejection = case.draft_attempts[0]["provider_rejection"]
    sheet = path.with_name(f"{rep.evaluation_id}.manual_review.md").read_text()
    if stage == "draft":  # the reviewer is told about this exact draft
        assert rejection == {"code": "rejected_code", "message": "no match"}
        assert "provider rejected this generation" in sheet
    else:
        assert rejection is None and "provider rejected this generation" not in sheet


def test_an_escalation_caused_by_provider_rejections_is_not_called_correct(mc, settings, tmp_path):
    """AGENT-026 accepts manual review, but here the provider's rejection produced it."""
    _, rep, _ = groq(mc, settings, tmp_path, RejectingGroq("draft", garbage=True), "AGENT-026")
    case = rep.cases[0]
    assert case.status == "manual_review" and case.passed  # the score itself is unchanged
    assert case.case_class == "UNKNOWN_CAUSE"


# ------------------------------------------------------------------ concern 2: verdicts file


@pytest.mark.parametrize("broken", ["{ not json", "[]", '{"key": "ACCEPTABLE"}'])
def test_a_broken_verdicts_file_is_refused_before_any_request(mc, settings, tmp_path, broken):
    ids = ("AGENT-001", "AGENT-002")
    h = mc.ScriptedGemini()
    _, r, _ = run(mc, settings, tmp_path, h, case_ids=ids, max_requests=3)
    path = tmp_path / "reports/gemini" / r.run_metadata["manual_review"]["verdicts_file"]
    path.write_text(broken)
    before = len(h.requests)
    with pytest.raises(RunRefused, match="verdicts file"):
        run(mc, settings, tmp_path, h, case_ids=ids, resume=r.run_metadata["run_id"])
    assert len(h.requests) == before and path.read_text() == broken


def test_a_file_broken_during_the_run_is_left_alone_and_the_report_is_written(
    mc, settings, tmp_path, monkeypatch
):
    def unreadable(path):
        raise draft_audit.VerdictsUnreadable("edited while running")

    monkeypatch.setattr(draft_audit, "load_verdicts", unreadable)
    path, rep, _ = run(mc, settings, tmp_path, mc.ScriptedGemini(), case_ids=("AGENT-001",))
    review = rep.run_metadata["manual_review"]
    assert path.exists() and review["status"] == "PENDING"
    assert review["verdicts_error"] == "edited while running"
    assert not (path.parent / review["verdicts_file"]).exists()  # nothing overwritten


# ------------------------------------------------------------------ concerns 3-6


def test_attempts_already_sent_are_recorded_when_the_budget_ends_on_a_retry():
    budget = Budget(max_requests=1)
    model = GeminiChatModel(
        GeminiSettings("gemini-x"),
        api_key="fake",
        sleep=lambda s: None,
        before_send=budget.before_send,
        transport=httpx.MockTransport(lambda r: httpx.Response(429, json={"error": {}})),
    )
    im = InstrumentedModel(model, "gemini", budget=budget)
    with pytest.raises(E.BudgetExhausted):
        im.chat(prefetched()[:2])
    assert [a["status"] for a in im.records[0]["http_attempts"]] == [429]
    assert budget.requests_sent == 1


def test_an_interrupted_request_keeps_its_full_reservation():
    budget = Budget(max_requests=5, daily_token_limit=100_000)

    def interrupt(request):
        raise KeyboardInterrupt

    model = GeminiChatModel(
        GeminiSettings("gemini-x"),
        api_key="fake",
        before_send=budget.before_send,
        transport=httpx.MockTransport(interrupt),
    )
    im = InstrumentedModel(model, "gemini", budget=budget)
    with pytest.raises(KeyboardInterrupt):
        im.chat(prefetched()[:2])
    assert im.records[0]["error_kind"] == "interrupted"
    assert budget.tokens_charged >= budget.output_reservation and budget.tokens_pending == 0


@pytest.mark.parametrize("changed", ["uv_lock", "synthetic_data"])
def test_resume_refused_when_dependencies_or_reference_data_change(
    mc, settings, tmp_path, monkeypatch, changed
):
    ids = ("AGENT-001", "AGENT-002")
    _, r, _ = run(mc, settings, tmp_path, mc.ScriptedGemini(), case_ids=ids, max_requests=3)
    if changed == "uv_lock":
        other = tmp_path / "uv.lock"
        other.write_text("different dependencies")
        monkeypatch.setattr(runner_mod, "UV_LOCK", other)
    else:
        monkeypatch.setattr(runner_mod, "_tree_sha256", lambda root: "different data")
    with pytest.raises(RunRefused, match="configuration or code changed"):
        run(
            mc,
            settings,
            tmp_path,
            mc.ScriptedGemini(),
            case_ids=ids,
            resume=r.run_metadata["run_id"],
        )


def test_the_data_hash_follows_content_and_names(tmp_path):
    (tmp_path / "a.csv").write_text("1")
    first = runner_mod._tree_sha256(tmp_path)
    (tmp_path / "a.csv").write_text("2")
    second = runner_mod._tree_sha256(tmp_path)
    (tmp_path / "a.csv").rename(tmp_path / "b.csv")
    assert len({first, second, runner_mod._tree_sha256(tmp_path)}) == 3


def test_resume_is_allowed_with_a_different_declared_rpm(mc, settings, tmp_path):
    ids = ("AGENT-001", "AGENT-002")
    _, r, _ = run(
        mc,
        settings,
        tmp_path,
        mc.ScriptedGemini(),
        case_ids=ids,
        max_requests=3,
        quota=mc.quota(requests_per_minute=10),
    )
    _, r2, _ = run(
        mc,
        settings,
        tmp_path,
        mc.ScriptedGemini(),
        case_ids=ids,
        resume=r.run_metadata["run_id"],
        quota=mc.quota(requests_per_minute=5),
    )
    assert {c.case_class for c in r2.cases} == {"PASS"}


def test_a_failed_request_transcript_has_the_request_and_error_but_no_key(mc, settings, tmp_path):
    run(mc, settings, tmp_path, strict(mc.ScriptedGemini()), case_ids=("AGENT-001",))
    (transcript,) = tmp_path.rglob("transcripts/*.jsonl")
    (line,) = transcript.read_text().splitlines()
    entry = json.loads(line)
    assert re.search("EXC-000001", json.dumps(entry["provider_payload"]["request"]["contents"]))
    assert entry["error"]["evidence"] == REAL_ERROR and entry["error"]["http_status"] == 400
    assert mc.TEST_KEY not in transcript.read_text()
    assert "x-goog-api-key" not in transcript.read_text().lower()


def test_the_output_reservation_used_is_recorded(mc, settings, tmp_path):
    _, rep, _ = run(
        mc,
        settings,
        tmp_path,
        mc.ScriptedGemini(),
        case_ids=("AGENT-001",),
        output_token_reservation=1500,
    )
    assert rep.run_metadata["segments"][0]["budget"]["output_token_reservation"] == 1500


def test_a_missing_key_is_a_clean_refusal(mc, settings, tmp_path, monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY")
    with pytest.raises(RunRefused, match="GEMINI_API_KEY is not set"):
        run(mc, settings, tmp_path, mc.ScriptedGemini(), case_ids=("AGENT-001",))
    assert not (tmp_path / "runs").exists()
