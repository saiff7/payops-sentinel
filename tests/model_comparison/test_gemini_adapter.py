"""Gemini adapter: translation, parsing, failure typing, retries, budget. Mocked HTTP only."""

from __future__ import annotations

import json

import httpx
import pytest

from payops_sentinel.model_comparison import errors as E
from payops_sentinel.model_comparison.http import RetryPolicy
from payops_sentinel.model_comparison.providers.gemini import (
    GeminiChatModel,
    GeminiSettings,
    const_to_enum,
)
from payops_sentinel.model_comparison.telemetry import Budget

TEST_KEY = "test-key-not-real-0123456789"


def gemini_response(parts, **extra):
    return {
        "candidates": [{"content": {"role": "model", "parts": parts}, "finishReason": "STOP"}],
        "usageMetadata": {
            "promptTokenCount": 100,
            "candidatesTokenCount": 20,
            "thoughtsTokenCount": 0,
            "totalTokenCount": 120,
        },
        "modelVersion": "gemini-test-flash-001",
        "responseId": "resp-1",
        **extra,
    }


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "get_batch_summary",
            "description": "Batch summary",
            "parameters": {
                "type": "object",
                "properties": {"batch_id": {"type": "string", "pattern": "^BATCH-\\d{6}$"}},
                "required": ["batch_id"],
                "additionalProperties": False,
            },
        },
    }
]
PREFETCHED = [
    {"role": "system", "content": "rules"},
    {"role": "user", "content": "Investigate EXC-000001"},
    {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "function": {
                    "name": "get_exception_details",
                    "arguments": {"exception_id": "EXC-000001"},
                }
            },
            {
                "function": {
                    "name": "get_exception_evidence",
                    "arguments": {"exception_id": "EXC-000001"},
                }
            },
        ],
    },
    {
        "role": "tool",
        "tool_name": "get_exception_details",
        "content": '{"employee_ref": "EMP-0005"}',
    },
    {"role": "tool", "tool_name": "get_exception_evidence", "content": "rejected: not offered"},
]


def model(handler, *, settings=None, budget=None, sleeps=None, policy=None) -> GeminiChatModel:
    return GeminiChatModel(
        settings or GeminiSettings(model_id="gemini-test-flash"),
        api_key=TEST_KEY,
        policy=policy or RetryPolicy(max_retries=2, backoff_s=1.0),
        transport=httpx.MockTransport(handler),
        sleep=(sleeps.append if sleeps is not None else lambda s: None),
        before_send=budget.before_send if budget else None,
    )


def ok(parts, **extra):
    return lambda request: httpx.Response(200, json=gemini_response(parts, **extra))


def test_request_translation_merges_tool_results_and_keeps_schemas():
    body = model(ok([])).build_request(PREFETCHED, TOOLS, None)
    assert body["systemInstruction"] == {"parts": [{"text": "rules"}]}
    roles = [c["role"] for c in body["contents"]]
    assert roles == ["user", "model", "user"]  # both tool results in ONE function-response turn
    calls = body["contents"][1]["parts"]
    assert [p["functionCall"]["name"] for p in calls] == [
        "get_exception_details",
        "get_exception_evidence",
    ]
    responses = body["contents"][2]["parts"]
    assert responses[0]["functionResponse"]["response"] == {"employee_ref": "EMP-0005"}
    assert responses[1]["functionResponse"]["response"] == {"result": "rejected: not offered"}
    decl = body["tools"][0]["functionDeclarations"][0]
    assert decl["parametersJsonSchema"] == TOOLS[0]["function"]["parameters"]  # unchanged
    assert body["generationConfig"] == {"temperature": 0.0, "seed": 7}
    # host-prefetched calls carry no thought signature (none was ever issued)
    assert all("thoughtSignature" not in p for p in calls)


def test_draft_stage_uses_json_schema_unchanged_unless_rewrite_is_chosen():
    schema = {"type": "object", "properties": {"flag": {"type": "boolean", "const": True}}}
    as_is = model(ok([])).build_request(PREFETCHED[:2], None, schema)["generationConfig"]
    assert as_is["responseMimeType"] == "application/json"
    assert as_is["responseJsonSchema"] == schema
    rewritten = model(ok([]), settings=GeminiSettings("gemini-x", schema_mode="const-to-enum"))
    config = rewritten.build_request(PREFETCHED[:2], None, schema)["generationConfig"]
    assert config["responseJsonSchema"]["properties"]["flag"] == {"type": "boolean", "enum": [True]}
    assert const_to_enum({"a": [{"const": 1}]}) == {"a": [{"enum": [1]}]}


def test_parses_calls_usage_version_and_echoes_the_models_own_signature():
    part = {"functionCall": {"name": "get_batch_summary", "args": {"batch_id": "BATCH-000001"}}}
    m = model(ok([{**part, "thoughtSignature": "sig-1"}, {"text": "thinking", "thought": True}]))
    reply = m.chat(PREFETCHED[:2], tools=TOOLS)
    assert reply.tool_calls[0].name == "get_batch_summary"
    assert reply.content == ""  # thought parts are never returned as content
    assert reply.usage == {
        "input_tokens": 100,
        "output_tokens": 20,
        "reasoning_tokens": 0,
        "total_tokens": 120,
    }
    assert reply.meta["provider_model_version"] == "gemini-test-flash-001"
    call = {"name": "get_batch_summary", "arguments": {"batch_id": "BATCH-000001"}}
    follow_up = [
        *PREFETCHED[:2],
        {"role": "assistant", "content": "", "tool_calls": [{"function": call}]},
        {"role": "tool", "tool_name": "get_batch_summary", "content": "{}"},
    ]
    body = m.build_request(follow_up, TOOLS, None)
    assert body["contents"][-2]["parts"][0]["thoughtSignature"] == "sig-1"


def test_missing_or_malformed_usage_is_reported_as_unavailable():
    m = model(
        lambda r: httpx.Response(
            200,
            json={
                "candidates": [{"content": {"parts": [{"text": "x"}]}, "finishReason": "STOP"}],
                "usageMetadata": {"promptTokenCount": "12"},
            },
        )
    )
    reply = m.chat(PREFETCHED[:2])
    assert reply.usage == {
        "input_tokens": None,
        "output_tokens": None,
        "reasoning_tokens": None,
        "total_tokens": None,
    }


@pytest.mark.parametrize(
    ("finish", "error", "kind"),
    [
        ("SAFETY", E.ProviderPolicyBlock, E.POLICY),
        ("MALFORMED_FUNCTION_CALL", E.AmbiguousProviderResponse, E.UNKNOWN),
        ("MISSING_THOUGHT_SIGNATURE", E.ThoughtSignatureStop, E.ADAPTER),
    ],
)
def test_finish_reasons_are_typed_without_guessing_blame(finish, error, kind):
    payload = gemini_response([])
    payload["candidates"][0]["finishReason"] = finish
    with pytest.raises(error) as info:
        model(lambda r: httpx.Response(200, json=payload)).chat(PREFETCHED[:2])
    assert info.value.kind == kind


@pytest.mark.parametrize(
    ("status", "message", "error"),
    [
        (
            400,
            "Function call is missing a thought_signature in functionCall parts.",
            E.ThoughtSignatureStop,
        ),
        (400, "Invalid JSON payload received.", E.AmbiguousProviderResponse),
        (401, "API key not valid.", E.ProviderConfigError),
        (404, "models/x is not found", E.ProviderConfigError),
    ],
)
def test_http_errors_are_typed(status, message, error):
    handler = lambda r: httpx.Response(status, json={"error": {"message": message, "status": "X"}})  # noqa: E731
    with pytest.raises(error) as info:
        model(handler).chat(PREFETCHED[:2])
    assert info.value.status == status
    if error is E.ThoughtSignatureStop:
        assert info.value.abort_run  # the stop condition: no methodology change


def test_rate_limit_is_retried_with_retry_after_then_reported():
    sleeps: list[float] = []
    handler = lambda r: httpx.Response(429, headers={"retry-after": "3"}, json={"error": {}})  # noqa: E731
    with pytest.raises(E.ProviderRateLimited) as info:
        model(handler, sleeps=sleeps).chat(PREFETCHED[:2])
    assert [a["status"] for a in info.value.attempts] == [429, 429, 429]
    assert sleeps == [3.0, 3.0]


def test_server_error_then_success():
    calls = iter(
        [httpx.Response(503, json={}), httpx.Response(200, json=gemini_response([{"text": "ok"}]))]
    )
    reply = model(lambda r: next(calls)).chat(PREFETCHED[:2])
    assert reply.content == "ok"
    assert [a["status"] for a in reply.meta["http_attempts"]] == [503, 200]


def test_timeout_after_bounded_retries():
    def handler(request):
        raise httpx.ReadTimeout("slow", request=request)

    with pytest.raises(E.ProviderTimeout) as info:
        model(handler).chat(PREFETCHED[:2])
    assert len(info.value.attempts) == 3


def test_budget_is_checked_before_every_http_attempt_including_retries():
    seen = []

    def handler(request):
        seen.append(1)
        return httpx.Response(
            429 if len(seen) == 1 else 200, json=gemini_response([{"text": "ok"}])
        )

    budget = Budget(max_requests=2)
    m = model(handler, budget=budget)
    m.chat(PREFETCHED[:2])  # one 429 + one retry = 2 attempts
    m.start_conversation()
    with pytest.raises(E.BudgetExhausted):
        m.chat(PREFETCHED[:2])
    assert len(seen) == 2  # the third attempt was never sent


def test_missing_key_refuses_and_key_never_reaches_the_record(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    with pytest.raises(E.ProviderConfigError):
        GeminiChatModel(GeminiSettings("gemini-x"))
    reply = model(ok([{"text": "x"}])).chat(PREFETCHED[:2])
    assert TEST_KEY not in json.dumps(reply.meta, default=str)


def test_model_id_cannot_change_the_request_path():
    with pytest.raises(ValueError):
        GeminiSettings(model_id="../../v1/other")
