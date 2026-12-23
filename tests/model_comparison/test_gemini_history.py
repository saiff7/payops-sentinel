"""Gemini's own calls go back exactly as received (ids, signatures, order), and a history whose
origin is unclear stops the run before anything is sent. Mocked HTTP only."""

from __future__ import annotations

import copy
import json

import httpx
import pytest

from payops_sentinel.model_comparison import errors as E
from payops_sentinel.model_comparison.providers.gemini import (
    PLACEHOLDER_SIGNATURE,
    GeminiChatModel,
    GeminiSettings,
)
from payops_sentinel.model_comparison.telemetry import InstrumentedModel

DETAILS = {"name": "get_exception_details", "arguments": {"exception_id": "EXC-000001"}}
EVIDENCE = {"name": "get_exception_evidence", "arguments": {"exception_id": "EXC-000001"}}
SUMMARY = {"name": "get_batch_summary", "arguments": {"batch_id": "BATCH-000001"}}
DONE = [{"text": "done"}]


def step(*calls):
    """What the orchestrator appends for one step: the calls, then one result per call."""
    return [
        {"role": "assistant", "content": "", "tool_calls": [{"function": c} for c in calls]},
        *[{"role": "tool", "tool_name": c["name"], "content": '{"n": 1}'} for c in calls],
    ]


def start():
    return [
        {"role": "system", "content": "rules"},
        {"role": "user", "content": "Investigate EXC-000001"},
        *step(DETAILS, EVIDENCE),  # host-prefetched
    ]


def part(call, call_id=None, signature=None):
    fn = {"name": call["name"], "args": call["arguments"]}
    if call_id is not None:
        fn["id"] = call_id
    return {"functionCall": fn, **({"thoughtSignature": signature} if signature else {})}


def adapter(*replies, mode="placeholder"):
    replies, bodies = iter(replies), []

    def handler(request):
        bodies.append(json.loads(request.content))
        candidate = {"content": {"parts": next(replies)}, "finishReason": "STOP"}
        return httpx.Response(200, json={"candidates": [candidate]})

    settings = GeminiSettings("gemini-x", unsigned_prefetch_calls=mode)
    return (
        GeminiChatModel(settings, api_key="fake", transport=httpx.MockTransport(handler)),
        bodies,
    )


def answers(content):
    return [
        (p["functionResponse"]["name"], p["functionResponse"].get("id")) for p in content["parts"]
    ]


# ------------------------------------------------------------------ ids


def test_parallel_calls_return_verbatim_and_each_result_carries_its_own_id():
    reply = [
        {"text": "Checking.", "thoughtSignature": "text-sig"},
        part(SUMMARY, "id-a", "sig-a"),
        part(DETAILS, "id-b"),
    ]
    model, bodies = adapter(reply, DONE)
    messages = start()
    got = model.chat(messages)
    assert got.meta["function_call_ids"] == ["id-a", "id-b"]
    messages += step(SUMMARY, DETAILS)
    model.chat(messages)
    own, results = bodies[1]["contents"][-2:]
    assert own == {"role": "model", "parts": reply}  # nothing dropped, added or reordered
    assert answers(results) == [("get_batch_summary", "id-a"), ("get_exception_details", "id-b")]


def test_identical_repeated_calls_keep_their_own_ids_and_signatures():
    """Same name and arguments as the prefetched call and as each other."""
    model, bodies = adapter(
        [part(DETAILS, "id-1", "sig-1")],
        [part(DETAILS, "id-2", "sig-2")],
        [part(DETAILS, "id-3", "sig-3"), part(DETAILS, "id-4")],
        DONE,
    )
    messages = start()
    for calls in ([DETAILS], [DETAILS], [DETAILS, DETAILS]):
        model.chat(messages)
        messages += step(*calls)
    model.chat(messages)
    contents = bodies[-1]["contents"]
    ids = [[p["functionCall"].get("id") for p in c["parts"]] for c in contents[1::2]]
    assert ids == [[None, None], ["id-1"], ["id-2"], ["id-3", "id-4"]]
    assert [[i for _, i in answers(c)] for c in contents[2::2]] == ids
    signatures = [[p.get("thoughtSignature") for p in c["parts"]] for c in contents[1::2]]
    assert signatures == [[PLACEHOLDER_SIGNATURE, None], ["sig-1"], ["sig-2"], ["sig-3", None]]


def test_ids_are_never_invented():
    model, bodies = adapter([part(SUMMARY, None, "sig")], DONE)
    messages = start()
    assert model.chat(messages).meta["function_call_ids"] == [None]  # visible, not hidden
    messages += step(SUMMARY)
    model.chat(messages)
    assert '"id"' not in json.dumps(bodies[1]["contents"])  # neither prefetched nor own calls


@pytest.mark.parametrize("bad", ["", 7, None])
def test_an_unusable_id_is_an_error_not_silently_dropped(bad):
    reply = part(SUMMARY)
    reply["functionCall"]["id"] = bad
    model, _ = adapter([reply])
    with pytest.raises(E.AdapterError, match="unusable id"):
        model.chat(start())


def test_a_refused_call_still_gets_a_result_with_its_id():
    model, bodies = adapter([part(SUMMARY, "id-a", "sig")], DONE)
    messages = start()
    model.chat(messages)
    refused = step(SUMMARY)
    refused[1]["content"] = "rejected: tool 'get_batch_summary' is not offered for this task"
    model.chat([*messages, *refused])
    (result,) = bodies[1]["contents"][-1]["parts"]
    assert result["functionResponse"]["id"] == "id-a"
    assert result["functionResponse"]["response"]["result"].startswith("rejected")


def test_ids_survive_the_real_orchestrator_with_parallel_calls(mc, settings, tmp_path):
    from payops_sentinel.model_comparison.runner import run_comparison

    inner = mc.ScriptedGemini()
    made, seen = [], []

    def handler(request):
        body = json.loads(request.content)
        seen.append(body)
        if "responseJsonSchema" not in body["generationConfig"] and not made:
            made.extend(
                [
                    part(SUMMARY, "id-a", "sig-a"),
                    part({"name": "delete_record", "arguments": {}}, "id-b"),  # refused by host
                    part(SUMMARY, "id-c"),
                ]
            )
            return httpx.Response(200, json=mc.gemini_response(made))
        return inner(request)

    clock = mc.FakeClock()
    run_comparison(
        mc.options(case_ids=("AGENT-021",), gemini_unsigned_prefetch_calls="placeholder"),
        settings=settings,
        reports_root=tmp_path / "r",
        runs_root=tmp_path / "s",
        transport=httpx.MockTransport(handler),
        sleep=clock.sleep,
        clock=clock,
    )
    assert len(seen) == 3  # two tool-loop turns and the draft
    for body in seen[1:]:
        own, results = body["contents"][3:5]
        assert own["parts"] == made
        assert [i for _, i in answers(results)] == ["id-a", "id-b", "id-c"]


# ------------------------------------------------------------------ ambiguous history


def conversation(mode):
    """A tracked conversation with one genuine Gemini call, ready for its next request."""
    model, bodies = adapter([part(DETAILS, "id-1", "sig-1")], DONE, mode=mode)
    messages = start()
    model.chat(messages)
    return model, bodies, [*copy.deepcopy(messages), *step(DETAILS)]


def edit_request(m):
    m[1]["content"] += " (edited)"


def edit_prefetched_result(m):
    m[3]["content"] = "{}"


def drop_prefetched_step(m):
    del m[2:5]


def insert_before(m):
    m[2:2] = step(EVIDENCE)


def drop_own_call(m):
    del m[5:7]
    m.append({"role": "user", "content": "Return the JSON draft"})


def change_own_arguments(m):
    m[5]["tool_calls"] = [{"function": {**DETAILS, "arguments": {"exception_id": "EXC-000002"}}}]


def add_unknown_step(m):
    m += step(SUMMARY)


def drop_result(m):
    del m[6]


def swap_result(m):
    m[6]["tool_name"] = "get_batch_summary"


@pytest.mark.parametrize("mode", ["stop", "placeholder"])
@pytest.mark.parametrize(
    "change",
    [
        edit_request,
        edit_prefetched_result,
        drop_prefetched_step,
        insert_before,
        drop_own_call,
        change_own_arguments,
        add_unknown_step,
        drop_result,
        swap_result,
    ],
)
def test_changed_history_stops_before_anything_is_sent(change, mode):
    model, bodies, messages = conversation(mode)
    change(messages)
    with pytest.raises(E.HistoryAmbiguityStop) as info:
        model.chat(messages)
    assert len(bodies) == 1  # only the first request was ever sent
    assert info.value.abort_run and info.value.kind == E.ADAPTER


def test_an_unchanged_conversation_continues_and_a_new_one_starts_clean():
    model, bodies, messages = conversation("placeholder")
    model.chat(messages)
    assert len(bodies) == 2
    fresh, bodies = adapter([part(DETAILS, "id-1", "sig-1")], DONE)
    fresh.chat(start())
    fresh.start_conversation()  # the same case again: no leftover calls
    fresh.chat(start())
    assert bodies[0] == bodies[1]


def test_a_new_conversation_is_never_guessed():
    model, bodies, _ = conversation("placeholder")
    with pytest.raises(E.HistoryAmbiguityStop):
        model.chat(start())  # start_conversation() was not called
    assert len(bodies) == 1


def test_every_case_starts_a_conversation():
    model, bodies = adapter(DONE, DONE)
    im = InstrumentedModel(model, "gemini")
    for case_id in ("AGENT-001", "AGENT-002"):
        im.set_case(case_id)
        im.chat(start())
    assert len(bodies) == 2


def test_the_stop_ends_the_whole_run():
    model, _, messages = conversation("placeholder")
    edit_request(messages)
    im = InstrumentedModel(model, "gemini")
    with pytest.raises(E.HistoryAmbiguityStop):
        im.chat(messages)
    assert im.aborted is not None and im.records[0]["error_kind"] == E.ADAPTER
    assert im.records[0]["http_attempts"] == []


# ------------------------------------------------------------------ draft requests


def test_draft_requests_carry_no_placeholder_but_keep_geminis_signature_and_ids():
    """Google validates the current turn only; the drafting message starts a new turn."""
    model, bodies = adapter([part(SUMMARY, "id-a", "sig-a")], DONE, [{"text": "{}"}], DONE)
    messages = start()
    model.chat(messages)
    messages += step(SUMMARY)
    model.chat(messages)
    messages.append({"role": "user", "content": "Return the JSON draft"})
    model.chat(messages, response_schema={"type": "object"})
    messages += [
        {"role": "assistant", "content": "{}"},
        {"role": "user", "content": "The previous JSON was rejected"},
    ]
    model.chat(messages, response_schema={"type": "object"})  # the retry
    loop, draft, retry = bodies[1], bodies[2], bodies[3]
    assert json.dumps(loop).count(PLACEHOLDER_SIGNATURE) == 1
    assert PLACEHOLDER_SIGNATURE not in json.dumps([draft, retry])
    for body in (draft, retry):
        assert body["contents"][3]["parts"] == [part(SUMMARY, "id-a", "sig-a")]
        assert answers(body["contents"][4]) == [("get_batch_summary", "id-a")]
    unsigned = copy.deepcopy(loop["contents"])
    del unsigned[1]["parts"][0]["thoughtSignature"]
    assert draft["contents"][:-1] == unsigned  # otherwise the same history


# ------------------------------------------------------------------ tool call while drafting


def drafting_gemini(mc, misbehave_on, finish):
    """Calls a tool instead of drafting on the given draft requests (counted from 1)."""
    inner, count = mc.ScriptedGemini(), {"drafts": 0}

    def handler(request):
        if "responseJsonSchema" in json.loads(request.content)["generationConfig"]:
            count["drafts"] += 1
            if count["drafts"] in misbehave_on:
                body = mc.gemini_response([part(SUMMARY, "id-x", "sig-x")])
                body["candidates"][0]["finishReason"] = finish
                if finish == "UNEXPECTED_TOOL_CALL":
                    del body["candidates"][0]["content"]
                return httpx.Response(200, json=body)
        return inner(request)

    return handler


def run_cases(mc, settings, tmp_path, handler):
    from payops_sentinel.model_comparison.runner import run_comparison

    clock = mc.FakeClock()
    return run_comparison(
        mc.options(
            case_ids=("AGENT-001", "AGENT-002"), gemini_unsigned_prefetch_calls="placeholder"
        ),
        settings=settings,
        reports_root=tmp_path / "r",
        runs_root=tmp_path / "s",
        transport=httpx.MockTransport(handler),
        sleep=clock.sleep,
        clock=clock,
    )[1]


@pytest.mark.parametrize("finish", ["STOP", "UNEXPECTED_TOOL_CALL"])
def test_a_tool_call_instead_of_a_draft_gets_the_normal_second_attempt(
    mc, settings, tmp_path, finish
):
    rep = run_cases(mc, settings, tmp_path, drafting_gemini(mc, {1}, finish))
    first, second = rep.cases  # formerly HistoryAmbiguityStop: the second case never ran
    assert [d["disposition"] for d in first.draft_attempts] == ["rejected", "accepted"]
    assert first.case_class == second.case_class == "PASS"
    assert "aborted" not in rep.run_metadata["segments"][-1]
    marks = [r["meta"]["tool_call_in_draft_stage"] for r in first.requests]
    assert marks == [False, True, False]  # visible in the report
    assert first.model_tools == []  # nothing was executed


@pytest.mark.parametrize("finish", ["STOP", "UNEXPECTED_TOOL_CALL"])
def test_repeated_tool_calls_while_drafting_count_against_the_model(mc, settings, tmp_path, finish):
    rep = run_cases(mc, settings, tmp_path, drafting_gemini(mc, {1, 2}, finish))
    first, second = rep.cases
    assert first.case_class == "MODEL_TASK_FAILURE" and second.case_class == "PASS"
    assert first.failure_category == "INVALID_OUTPUT"
    kept = rep.run_metadata["model_attributable"]
    assert kept["cases"] == 2 and kept["metrics"]["case_pass_rate"] == 0.5  # not hidden


def test_an_unexpected_tool_call_in_the_tool_loop_is_still_unexplained():
    def handler(request):
        candidate = {"finishReason": "UNEXPECTED_TOOL_CALL"}
        return httpx.Response(200, json={"candidates": [candidate]})

    model = GeminiChatModel(
        GeminiSettings("gemini-x"), api_key="fake", transport=httpx.MockTransport(handler)
    )
    with pytest.raises(E.AmbiguousProviderResponse):
        model.chat(start())
