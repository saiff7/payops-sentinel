"""Groq (OpenAI-compatible ``/chat/completions``) as a ``ChatModel``; default model
``openai/gpt-oss-120b``.

Translation only:
- assistant tool calls get deterministic ids (``call_<message>_<n>``); each following tool message
  is paired with the next pending id, which matches the orchestrator's one-result-per-call order.
- tool arguments arrive as a JSON string: an object is passed on; anything else is passed on
  unparsed so the host guardrail (not the adapter) rejects it.
- draft stage -> ``response_format: json_schema`` (``strict`` recorded; default best-effort).
- If Groq rejects a generation (HTTP 400 that carries ``failed_generation``), that generation is
  handed to the host validator as ordinary content, flagged ``provider_rejected_output``; the
  cause stays UNKNOWN unless evidence shows otherwise. Reasoning text is never put in content.
"""

from __future__ import annotations

import json
import os
import re
from collections import deque
from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import Any

import httpx

from payops_sentinel.agent.ollama_client import ModelReply, ToolCallRequest
from payops_sentinel.model_comparison import errors as E
from payops_sentinel.model_comparison.http import (
    DEFAULT_POLICY,
    ProviderHttp,
    RetryPolicy,
    attempts_exceeded_retry_after,
    rate_limit_headers,
)
from payops_sentinel.model_comparison.key_redaction import redact_known, register_secret
from payops_sentinel.model_comparison.providers import error_body, int_or_none

BASE_URL = "https://api.groq.com/openai/v1"
MODEL_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._/\-]{1,80}$")
REASONING_EFFORTS = {None, "low", "medium", "high"}


@dataclass(frozen=True)
class GroqSettings:
    model_id: str = "openai/gpt-oss-120b"
    temperature: float = 0.0
    seed: int | None = 7
    reasoning_effort: str | None = None  # None: provider default (recorded as such)
    strict_schema: bool = False

    def __post_init__(self) -> None:
        if not MODEL_ID_RE.fullmatch(self.model_id):
            raise ValueError("invalid Groq model id")
        if self.reasoning_effort not in REASONING_EFFORTS:
            raise ValueError("reasoning_effort must be low, medium or high")


class GroqChatModel:
    provider = "groq"

    def __init__(
        self,
        settings: GroqSettings,
        *,
        api_key: str | None = None,
        policy: RetryPolicy = DEFAULT_POLICY,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] | None = None,
        before_send: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
    ) -> None:
        key = api_key or os.environ.get("GROQ_API_KEY")
        if not key:
            raise E.ProviderConfigError("GROQ_API_KEY is not set")
        register_secret(key)
        self.settings = settings
        self.model_name = settings.model_id
        kwargs: dict[str, Any] = {"transport": transport, "before_send": before_send}
        if sleep is not None:
            kwargs["sleep"] = sleep
        self._http = ProviderHttp(
            BASE_URL,
            {"authorization": f"Bearer {key}", "content-type": "application/json"},
            policy,
            **kwargs,
        )

    def describe(self) -> str:
        return f"groq:{self.model_name}"  # no network call

    def settings_record(self) -> dict[str, Any]:
        return {
            **asdict(self.settings),
            "reasoning_effort": self.settings.reasoning_effort or "provider-default",
            "reasoning_note": "gpt-oss reasoning cannot be disabled (Groq docs list low/medium/"
            "high); reasoning text is excluded from the conversation",
        }

    # ------------------------------------------------------------------ request

    def build_request(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        response_schema: dict[str, Any] | None,
    ) -> dict[str, Any]:
        out: list[dict[str, Any]] = []
        pending: deque[str] = deque()
        for index, m in enumerate(messages):
            role = m["role"]
            if role in ("system", "user"):
                out.append({"role": role, "content": m["content"]})
            elif role == "assistant":
                entry: dict[str, Any] = {"role": "assistant", "content": m.get("content") or ""}
                calls = []
                for n, call in enumerate(m.get("tool_calls") or []):
                    fn = call["function"]
                    call_id = f"call_{index}_{n}"
                    pending.append(call_id)
                    args = fn["arguments"]
                    calls.append(
                        {
                            "id": call_id,
                            "type": "function",
                            "function": {
                                "name": fn["name"],
                                "arguments": json.dumps(args)
                                if isinstance(args, dict)
                                else str(args),
                            },
                        }
                    )
                if calls:
                    entry["tool_calls"] = calls
                out.append(entry)
            elif role == "tool":
                if not pending:
                    raise E.AdapterError("tool result without a pending tool call")
                out.append(
                    {"role": "tool", "tool_call_id": pending.popleft(), "content": m["content"]}
                )
            else:
                raise E.AdapterError(f"unsupported message role {role!r}")
        body: dict[str, Any] = {
            "model": self.model_name,
            "messages": out,
            "temperature": self.settings.temperature,
        }
        if self.settings.seed is not None:
            body["seed"] = self.settings.seed
        if self.settings.reasoning_effort:
            body["reasoning_effort"] = self.settings.reasoning_effort
        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"
        if response_schema is not None:
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": "AgentInvestigationDraft",
                    "schema": response_schema,
                    "strict": self.settings.strict_schema,
                },
            }
        return body

    # ------------------------------------------------------------------ response

    def chat(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        response_schema: dict[str, Any] | None = None,
    ) -> ModelReply:
        body = self.build_request(messages, tools, response_schema)
        try:
            response, attempts = self._http.post("/chat/completions", body)
            return self.parse(response, attempts, body)
        except E.ProviderError as exc:
            exc.transcript = {"request": body}  # kept for attribution (git-ignored transcripts)
            raise

    def parse(
        self, response: httpx.Response, attempts: list[dict[str, Any]], body: dict[str, Any]
    ) -> ModelReply:
        status = response.status_code
        if status != 200:
            return self._from_error(response, attempts, body)
        try:
            data = response.json()
            choice = data["choices"][0]
            message = choice["message"]
            calls = []
            unparsed = False
            for c in message.get("tool_calls") or []:
                raw = c["function"].get("arguments")
                try:
                    args: Any = json.loads(raw) if isinstance(raw, str) else raw
                except ValueError:
                    args = raw
                if not isinstance(args, dict):
                    unparsed = True  # passed on as-is: the host guardrail rejects it
                calls.append(
                    ToolCallRequest(name=str(c["function"].get("name", "")), arguments=args)
                )
            usage_raw = data.get("usage") or {}
            details = usage_raw.get("completion_tokens_details") or {}
            usage = {
                "input_tokens": int_or_none(usage_raw.get("prompt_tokens")),
                "output_tokens": int_or_none(usage_raw.get("completion_tokens")),
                "reasoning_tokens": int_or_none(details.get("reasoning_tokens")),
                "total_tokens": int_or_none(usage_raw.get("total_tokens")),
            }
            meta = {
                "provider_model_version": data.get("model"),
                "system_fingerprint": data.get("system_fingerprint"),
                "response_id": data.get("id") or (data.get("x_groq") or {}).get("id"),
                "finish_reason": choice.get("finish_reason"),
                "reasoning_chars": len(message.get("reasoning") or ""),
                "unparsed_tool_arguments": unparsed,
                "timing_s": {
                    k: usage_raw.get(k)
                    for k in ("queue_time", "prompt_time", "completion_time", "total_time")
                    if k in usage_raw
                },
                "http_attempts": attempts,
                "rate_limit": rate_limit_headers(response),
                "transcript": {"request": body, "response": data},
            }
            return ModelReply(
                content=redact_known(message.get("content") or ""),
                tool_calls=tuple(calls),
                usage=usage,
                meta=meta,
            )
        except (ValueError, KeyError, TypeError, IndexError, AttributeError) as exc:
            raise E.AdapterError(
                f"unexpected response shape: {type(exc).__name__}", status=status, attempts=attempts
            ) from exc

    def _from_error(
        self, response: httpx.Response, attempts: list[dict[str, Any]], body: dict[str, Any]
    ) -> ModelReply:
        status = response.status_code
        err = error_body(response.text)
        code = str(err.get("code") or err.get("type") or status)
        message = str(err.get("message", ""))[:500]
        kwargs = {"code": code, "status": status, "attempts": attempts, "evidence": message or None}
        failed = err.get("failed_generation")
        if status == 400 and isinstance(failed, str) and failed:
            # The provider rejected text the model generated. Let the host validator judge it;
            # attribution stays UNKNOWN unless the evidence settles it.
            return ModelReply(
                content=failed,
                usage=None,
                meta={
                    "provider_rejected_output": True,
                    "provider_error_code": code,
                    "provider_error_message": message,
                    "http_attempts": attempts,
                    "rate_limit": rate_limit_headers(response),
                    "transcript": {"request": body, "response_error": err},
                },
            )
        if status in (401, 403, 404):
            raise E.ProviderConfigError(f"HTTP {status}", **kwargs)
        if status == 429 and attempts_exceeded_retry_after(attempts):
            raise E.ProviderQuotaExhausted("Retry-After exceeds the permitted wait", **kwargs)
        if status == 429:
            raise E.ProviderRateLimited("rate limited after retries", **kwargs)
        if status in (408, 413, 498) or status >= 500:
            raise E.ProviderUnavailable(f"HTTP {status}", **kwargs)
        raise E.AmbiguousProviderResponse(f"HTTP {status}", **kwargs)
