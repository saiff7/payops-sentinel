"""Groq adapter: id pairing, argument pass-through, reasoning isolation, errors. Mocked HTTP."""

from __future__ import annotations

import json

import httpx
import pytest

from payops_sentinel.agent.guardrails import GuardrailViolation, validate_tool_call
from payops_sentinel.model_comparison import errors as E
from payops_sentinel.model_comparison.http import RetryPolicy
from payops_sentinel.model_comparison.providers.groq import GroqChatModel, GroqSettings

TEST_KEY = "test-key-not-real-0123456789"

MESSAGES = [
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
    {"role": "tool", "tool_name": "get_exception_details", "content": "{}"},
    {"role": "tool", "tool_name": "get_exception_evidence", "content": "{}"},
]


def completion(message: dict, usage: dict | None = None) -> dict:
    return {
        "id": "chatcmpl-1",
        "model": "openai/gpt-oss-120b",
        "system_fingerprint": "fp_1",
        "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
        "usage": usage
        if usage is not None
        else {
            "prompt_tokens": 300,
            "completion_tokens": 40,
            "total_tokens": 340,
            "queue_time": 0.01,
        },
    }


def model(handler, settings=None) -> GroqChatModel:
    return GroqChatModel(
        settings or GroqSettings(),
        api_key=TEST_KEY,
        policy=RetryPolicy(max_retries=1, backoff_s=0.0),
        transport=httpx.MockTransport(handler),
        sleep=lambda s: None,
    )


def test_tool_call_ids_are_paired_by_position():
    body = model(lambda r: None).build_request(MESSAGES, None, None)
    ids = [c["id"] for c in body["messages"][2]["tool_calls"]]
    assert ids == ["call_2_0", "call_2_1"]
    assert [m["tool_call_id"] for m in body["messages"][3:]] == ids
    assert json.loads(body["messages"][2]["tool_calls"][0]["function"]["arguments"]) == {
        "exception_id": "EXC-000001"
    }
    with pytest.raises(E.AdapterError):
        model(lambda r: None).build_request(MESSAGES[:2] + MESSAGES[3:4], None, None)


def test_settings_are_sent_only_when_chosen_and_schema_is_best_effort_by_default():
    m = model(lambda r: None)
    body = m.build_request(MESSAGES[:2], None, {"type": "object"})
    assert "reasoning_effort" not in body  # provider default, recorded as such
    assert body["temperature"] == 0.0 and body["seed"] == 7
    assert body["response_format"]["json_schema"]["strict"] is False
    low = model(lambda r: None, GroqSettings(reasoning_effort="low", strict_schema=True))
    body = low.build_request(MESSAGES[:2], None, {"type": "object"})
    assert body["reasoning_effort"] == "low"
    assert body["response_format"]["json_schema"]["strict"] is True
    assert m.settings_record()["reasoning_effort"] == "provider-default"


def test_parses_arguments_and_passes_invalid_ones_to_the_host_guardrail():
    message = {
        "role": "assistant",
        "content": None,
        "reasoning": "private chain of thought",
        "tool_calls": [
            {
                "id": "a",
                "type": "function",
                "function": {
                    "name": "get_batch_summary",
                    "arguments": '{"batch_id": "BATCH-000001"}',
                },
            },
            {
                "id": "b",
                "type": "function",
                "function": {"name": "get_batch_summary", "arguments": "{not json"},
            },
        ],
    }
    reply = model(lambda r: httpx.Response(200, json=completion(message))).chat(MESSAGES[:2])
    assert reply.tool_calls[0].arguments == {"batch_id": "BATCH-000001"}
    assert reply.tool_calls[1].arguments == "{not json"
    assert reply.content == ""  # reasoning text is never content
    assert "private chain" not in json.dumps(
        {k: v for k, v in reply.meta.items() if k != "transcript"}
    )
    assert reply.meta["unparsed_tool_arguments"] is True
    with pytest.raises(GuardrailViolation) as info:  # the host, not the adapter, rejects it
        validate_tool_call("get_batch_summary", reply.tool_calls[1].arguments)
    assert info.value.category == "REJECTED_INVALID_ARGUMENTS"


def test_usage_rate_limit_headers_and_missing_usage():
    headers = {
        "x-ratelimit-limit-requests": "1000",
        "x-ratelimit-remaining-tokens": "7500",
        "server": "x",
    }
    reply = model(
        lambda r: httpx.Response(200, headers=headers, json=completion({"content": "hi"}))
    ).chat(MESSAGES[:2])
    assert reply.usage["input_tokens"] == 300 and reply.usage["reasoning_tokens"] is None
    assert reply.meta["rate_limit"] == {
        "x-ratelimit-limit-requests": "1000",
        "x-ratelimit-remaining-tokens": "7500",
    }
    bare = model(lambda r: httpx.Response(200, json=completion({"content": "hi"}, usage={}))).chat(
        MESSAGES[:2]
    )
    assert set(bare.usage.values()) == {None}


def test_rejected_generation_goes_to_the_host_validator_flagged_not_blamed():
    err = {
        "error": {
            "message": "Failed to call a function.",
            "code": "tool_use_failed",
            "failed_generation": '{"exception_id": "EXC-000001"}',
        }
    }
    reply = model(lambda r: httpx.Response(400, json=err)).chat(MESSAGES[:2])
    assert reply.content == '{"exception_id": "EXC-000001"}'
    assert reply.meta["provider_rejected_output"] is True
    assert reply.meta["provider_error_code"] == "tool_use_failed"


@pytest.mark.parametrize(
    ("status", "error", "kind"),
    [
        (400, E.AmbiguousProviderResponse, E.UNKNOWN),
        (422, E.AmbiguousProviderResponse, E.UNKNOWN),
        (401, E.ProviderConfigError, E.CONFIGURATION),
        (413, E.ProviderUnavailable, E.PROVIDER),
        (498, E.ProviderUnavailable, E.PROVIDER),
        (429, E.ProviderRateLimited, E.PROVIDER),
        (503, E.ProviderUnavailable, E.PROVIDER),
    ],
)
def test_http_errors_are_typed(status, error, kind):
    handler = lambda r: httpx.Response(status, json={"error": {"message": "m", "code": "c"}})  # noqa: E731
    with pytest.raises(error) as info:
        model(handler).chat(MESSAGES[:2])
    assert info.value.kind == kind


def test_missing_key(monkeypatch):
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    with pytest.raises(E.ProviderConfigError):
        GroqChatModel(GroqSettings())
