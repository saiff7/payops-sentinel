"""Google Gemini (REST ``models/{id}:generateContent``) as a ``ChatModel``.

Translation only:
- system messages -> ``systemInstruction``; assistant tool calls -> ``functionCall`` parts;
  consecutive tool results -> one turn of ``functionResponse`` parts.
- tools -> ``functionDeclarations`` with ``parametersJsonSchema`` (JSON Schema, unchanged);
  draft stage -> ``responseMimeType: application/json`` + ``responseJsonSchema``.
- A reply in which Gemini calls tools is stored exactly as received and sent back unchanged, so
  function-call ids, thought signatures and part order are preserved. Each ``functionResponse``
  carries the id of its own call. Ids are never invented: host-prefetched calls have none.
- Host-prefetched calls have no signature. By default they are sent unsigned, and a "missing
  thought signature" response stops the run (ThoughtSignatureStop).
- Opt-in ``unsigned_prefetch_calls="placeholder"``: Google documents a dummy signature for
  function calls the API did not generate, as a last resort that reduces model performance. It is
  put only on the first call of the host-prefetched step (where Google expects the signature of
  parallel calls), and only while that step is in the current turn: Google does not validate
  previous turns, so draft requests, which start a new turn, don't carry it.
- Every tool call in the history must be provably Gemini's or provably the host's. The runner
  announces each new conversation (one per case); within one, only an exact extension of the last
  request is accepted. Otherwise HistoryAmbiguityStop ends the run before anything is sent.
"""

from __future__ import annotations

import copy
import json
import os
import re
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from typing import Any

import httpx

from payops_sentinel.agent.ollama_client import ModelReply, ToolCallRequest
from payops_sentinel.hashing import canonical_json, sha256_hex
from payops_sentinel.model_comparison import errors as E
from payops_sentinel.model_comparison.http import (
    DEFAULT_POLICY,
    ProviderHttp,
    RetryPolicy,
    attempts_exceeded_retry_after,
    header_retry_after_s,
    rate_limit_headers,
)
from payops_sentinel.model_comparison.key_redaction import (
    redact,
    redact_known,
    register_secret,
)
from payops_sentinel.model_comparison.providers import error_body, int_or_none

BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
MODEL_ID_RE = re.compile(r"^[a-z0-9][a-z0-9.\-]{1,80}$")
POLICY_FINISH = {"SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII", "RECITATION", "IMAGE_SAFETY"}
AMBIGUOUS_FINISH = {
    "MALFORMED_FUNCTION_CALL",
    "MALFORMED_RESPONSE",
    "UNEXPECTED_TOOL_CALL",
    "TOO_MANY_TOOL_CALLS",
}
# https://aistudio.google.com/docs/thought-signatures?generate-content=true (FAQ) and
# https://docs.cloud.google.com/vertex-ai/generative-ai/docs/thought-signatures
PLACEHOLDER_SIGNATURE = "skip_thought_signature_validator"
PLACEHOLDER_WARNING = (
    'Google: "this should be a last resort as it will negatively impact model performance"; '
    'injecting function calls is "strongly discouraged"'
)
SIGNATURE_MARKERS = ("thought_signature", "thoughtsignature", "thought signature")
# Request problems Google reports with HTTP 400/403 that mean "this configuration cannot work"
# (e.g. an invalid API key is HTTP 400 API_KEY_INVALID, not 401): stop the run; never blame the
# model.
CONFIG_STATUSES = {"UNAUTHENTICATED", "PERMISSION_DENIED", "FAILED_PRECONDITION"}
CONFIG_REASONS = {
    "API_KEY_INVALID",
    "API_KEY_EXPIRED",
    "API_KEY_SERVICE_BLOCKED",
    "SERVICE_DISABLED",
}


@dataclass(frozen=True)
class GeminiSettings:
    model_id: str
    temperature: float = 0.0
    seed: int | None = 7
    thinking_level: str | None = None  # None: provider default (recorded as such)
    schema_mode: str = "as-is"  # "as-is" or "const-to-enum" (recorded; never automatic)
    unsigned_prefetch_calls: str = "stop"  # "stop" or "placeholder" (recorded; never automatic)

    def __post_init__(self) -> None:
        if not MODEL_ID_RE.fullmatch(self.model_id):
            raise ValueError("invalid Gemini model id")
        if self.schema_mode not in {"as-is", "const-to-enum"}:
            raise ValueError("schema_mode must be 'as-is' or 'const-to-enum'")
        if self.unsigned_prefetch_calls not in {"stop", "placeholder"}:
            raise ValueError("unsigned_prefetch_calls must be 'stop' or 'placeholder'")


def const_to_enum(schema: Any) -> Any:
    """Documented, opt-in schema rewrite: ``{"const": v}`` -> ``{"enum": [v]}`` (same meaning)."""
    if isinstance(schema, dict):
        out = {k: const_to_enum(v) for k, v in schema.items() if k != "const"}
        if "const" in schema:
            out["enum"] = [schema["const"]]
        return out
    if isinstance(schema, list):
        return [const_to_enum(v) for v in schema]
    return schema


def _error_details(err: dict[str, Any]) -> list[dict[str, Any]]:
    details = err.get("details")
    return [d for d in details if isinstance(d, dict)] if isinstance(details, list) else []


def gemini_retry_after_s(response: httpx.Response) -> float | None:
    """``Retry-After`` header, else a ``google.rpc.RetryInfo`` ``retryDelay`` such as "37s"."""
    header = header_retry_after_s(response)
    if header is not None:
        return header
    for d in _error_details(error_body(response.text)):
        delay = d.get("retryDelay")
        if isinstance(delay, str) and delay.endswith("s"):
            try:
                return float(delay[:-1])
            except ValueError:
                return None
    return None


def _digest(messages: list[dict[str, Any]]) -> str:
    return sha256_hex(canonical_json(messages))


def _placeholders(body: dict[str, Any]) -> int:
    return sum(
        1
        for c in body["contents"]
        for part in c["parts"]
        if part.get("thoughtSignature") == PLACEHOLDER_SIGNATURE
    )


@dataclass(frozen=True)
class _History:
    """The last request of the current conversation and the origin of its tool calls."""

    length: int = 0
    digest: str = ""
    host_step: int | None = None  # index of the message holding the host-prefetched calls
    own: dict[int, list[dict[str, Any]]] = field(default_factory=dict)  # Gemini's reply parts


def _host_step(messages: list[dict[str, Any]]) -> int | None:
    """Index of the host-prefetched step at the start of a conversation: system messages, one user
    request, then at most one step of tool calls with its results. Otherwise it is ambiguous."""
    rest = [(i, m) for i, m in enumerate(messages) if m["role"] != "system"]
    if [m["role"] for _, m in rest] == ["user"]:
        return None
    if len(rest) > 1 and rest[0][1]["role"] == "user" and rest[1][1].get("tool_calls"):
        results = rest[2:]
        if len(results) == len(rest[1][1]["tool_calls"]) and all(
            m["role"] == "tool" for _, m in results
        ):
            return rest[1][0]
    raise E.HistoryAmbiguityStop(
        "a conversation must start with one request and at most one complete step of "
        "host-prefetched calls; nothing sent"
    )


class GeminiChatModel:
    provider = "gemini"

    def __init__(
        self,
        settings: GeminiSettings,
        *,
        api_key: str | None = None,
        policy: RetryPolicy = DEFAULT_POLICY,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] | None = None,
        before_send: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
    ) -> None:
        key = api_key or os.environ.get("GEMINI_API_KEY")
        if not key:
            raise E.ProviderConfigError("GEMINI_API_KEY is not set")
        register_secret(key)
        self.settings = settings
        self.model_name = settings.model_id
        kwargs: dict[str, Any] = {
            "transport": transport,
            "before_send": before_send,
            "retry_after": gemini_retry_after_s,
        }
        if sleep is not None:
            kwargs["sleep"] = sleep
        self._http = ProviderHttp(
            BASE_URL, {"x-goog-api-key": key, "content-type": "application/json"}, policy, **kwargs
        )
        self._history = _History()  # who made each tool call in the current conversation
        self._reply_parts: list[dict[str, Any]] = []  # parts of the last reply, as received

    def describe(self) -> str:
        return f"gemini:{self.model_name}"  # no network call

    def settings_record(self) -> dict[str, Any]:
        return {
            **asdict(self.settings),
            "thinking_level": self.settings.thinking_level or "provider-default",
            "temperature_note": "Google documents temperature as ignored on Gemini 3.5 Flash and "
            "newer; the requested value is recorded, the effective value is not reported",
            **(
                {"unsigned_prefetch_calls_note": PLACEHOLDER_WARNING}
                if self.settings.unsigned_prefetch_calls == "placeholder"
                else {}
            ),
        }

    # ------------------------------------------------------------------ who made each call

    def start_conversation(self) -> None:
        """Called at the start of every case. The adapter never guesses that a history which
        doesn't match is a new conversation: that could turn Gemini's call into a host call."""
        self._history = _History()

    def _history_for(self, messages: list[dict[str, Any]]) -> _History:
        """The origin of every tool call in ``messages``. After the first request of a
        conversation, only an exact extension of the previous request is accepted."""
        history = self._history
        if not history.length:
            history = _History(host_step=_host_step(messages))
        elif (
            len(messages) <= history.length or _digest(messages[: history.length]) != history.digest
        ):
            raise E.HistoryAmbiguityStop(
                "earlier messages changed since the last request, so it's unclear who made each "
                "tool call; nothing sent"
            )
        steps = {i for i, m in enumerate(messages) if m.get("tool_calls")}
        expected = set(history.own) | ({history.host_step} - {None})
        if steps != expected:
            raise E.HistoryAmbiguityStop(
                f"tool calls at messages {sorted(steps)}, but only {sorted(expected)} have a known "
                "origin; nothing sent"
            )
        for index, parts in history.own.items():
            returned = [
                (p["functionCall"].get("name", ""), p["functionCall"].get("args") or {})
                for p in parts
                if "functionCall" in p
            ]
            calls = [c["function"] for c in messages[index]["tool_calls"]]
            if returned != [(c["name"], c["arguments"]) for c in calls]:
                raise E.HistoryAmbiguityStop(
                    f"message {index} differs from the calls Gemini returned; nothing sent"
                )
        return history

    def _host_parts(self, message: dict[str, Any], in_current_turn: bool) -> list[dict[str, Any]]:
        parts: list[dict[str, Any]] = []
        for call in message["tool_calls"]:
            fn = call["function"]
            args = fn["arguments"] if isinstance(fn["arguments"], dict) else {}
            parts.append({"functionCall": {"name": fn["name"], "args": args}})
        if in_current_turn and self.settings.unsigned_prefetch_calls == "placeholder":
            parts[0]["thoughtSignature"] = PLACEHOLDER_SIGNATURE
        return parts

    # ------------------------------------------------------------------ request

    def build_request(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        response_schema: dict[str, Any] | None,
    ) -> dict[str, Any]:
        system = "\n\n".join(m["content"] for m in messages if m["role"] == "system")
        history = self._history_for(messages)
        # Google: a turn begins with the most recent user message that is not a functionResponse
        turn_start = max((i for i, m in enumerate(messages) if m["role"] == "user"), default=-1)
        contents: list[dict[str, Any]] = []
        waiting: list[dict[str, Any]] = []  # functionCalls still to be answered, in order
        for index, m in enumerate(messages):
            role = m["role"]
            if waiting and role != "tool":
                raise E.HistoryAmbiguityStop(f"message {index}: a tool call has no result")
            if role == "system":
                continue
            if role == "user":
                contents.append({"role": "user", "parts": [{"text": m["content"]}]})
            elif role == "assistant":
                if m.get("tool_calls"):
                    if index in history.own:
                        parts = copy.deepcopy(history.own[index])  # exactly as received
                    else:
                        parts = [{"text": m["content"]}] if m.get("content") else []
                        parts += self._host_parts(m, index > turn_start)
                    waiting = [p["functionCall"] for p in parts if "functionCall" in p]
                else:
                    parts = [{"text": m["content"]}] if m.get("content") else []
                if parts:
                    contents.append({"role": "model", "parts": parts})
            elif role == "tool":
                name = m.get("tool_name", "")
                if not waiting or waiting[0].get("name", "") != name:
                    raise E.HistoryAmbiguityStop(f"message {index}: result matches no tool call")
                call = waiting.pop(0)
                try:
                    value = json.loads(m["content"])
                except ValueError:
                    value = None
                response = value if isinstance(value, dict) else {"result": m["content"]}
                answer: dict[str, Any] = {"name": name, "response": response}
                if "id" in call:
                    answer["id"] = call["id"]
                part = {"functionResponse": answer}
                if messages[index - 1]["role"] == "tool":  # one turn holds all parallel results
                    contents[-1]["parts"].append(part)
                else:
                    contents.append({"role": "user", "parts": [part]})
            else:
                raise E.AdapterError(f"unsupported message role {role!r}")
        if waiting:
            raise E.HistoryAmbiguityStop("the last tool call has no result")
        config: dict[str, Any] = {"temperature": self.settings.temperature}
        if self.settings.seed is not None:
            config["seed"] = self.settings.seed
        if self.settings.thinking_level:
            config["thinkingConfig"] = {"thinkingLevel": self.settings.thinking_level}
        if response_schema is not None:
            schema = response_schema
            if self.settings.schema_mode == "const-to-enum":
                schema = const_to_enum(schema)
            config["responseMimeType"] = "application/json"
            config["responseJsonSchema"] = schema
        body: dict[str, Any] = {"contents": contents, "generationConfig": config}
        if system:
            body["systemInstruction"] = {"parts": [{"text": system}]}
        if tools:
            body["tools"] = [
                {
                    "functionDeclarations": [
                        {
                            "name": t["function"]["name"],
                            "description": t["function"].get("description", ""),
                            "parametersJsonSchema": t["function"]["parameters"],
                        }
                        for t in tools
                    ]
                }
            ]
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
        history = self._history_for(messages)
        try:
            response, attempts = self._http.post(f"/models/{self.model_name}:generateContent", body)
            reply = self.parse(response, attempts, body)
            own = dict(history.own)
            # The orchestrator appends the calls of a tool-loop reply as the next message. In the
            # draft stage no tools are offered: it ignores any call and judges the text alone.
            if reply.tool_calls and response_schema is None:
                own[len(messages)] = self._reply_parts
            self._history = _History(len(messages), _digest(messages), history.host_step, own)
            return reply
        except E.ProviderError as exc:
            exc.transcript = {"request": body}  # kept for attribution (git-ignored transcripts)
            raise

    def parse(
        self, response: httpx.Response, attempts: list[dict[str, Any]], body: dict[str, Any]
    ) -> ModelReply:
        status = response.status_code
        if status != 200:
            self._raise_for_status(response, attempts)
        try:
            data = response.json()
        except ValueError as exc:
            raise E.AdapterError("response is not JSON", status=status, attempts=attempts) from exc
        try:
            return self._reply(data, attempts, body, response)
        except E.ProviderError:
            raise
        except (KeyError, TypeError, AttributeError, IndexError) as exc:
            raise E.AdapterError(
                f"unexpected response shape: {type(exc).__name__}", status=status, attempts=attempts
            ) from exc

    def _reply(
        self,
        data: dict[str, Any],
        attempts: list[dict[str, Any]],
        body: dict[str, Any],
        response: httpx.Response,
    ) -> ModelReply:
        feedback = data.get("promptFeedback") or {}
        if feedback.get("blockReason"):
            raise E.ProviderPolicyBlock(
                "prompt blocked", code=str(feedback["blockReason"]), attempts=attempts
            )
        candidates = data.get("candidates") or []
        if not candidates:
            raise E.AmbiguousProviderResponse(
                "no candidates", code="NO_CANDIDATES", attempts=attempts
            )
        candidate = candidates[0]
        finish = candidate.get("finishReason")
        evidence = redact(str(candidate.get("finishMessage") or ""))[:500] or None
        if finish == "MISSING_THOUGHT_SIGNATURE":
            raise E.ThoughtSignatureStop(
                "thought signature required", code=finish, attempts=attempts, evidence=evidence
            )
        if finish in POLICY_FINISH:
            raise E.ProviderPolicyBlock("response blocked", code=finish, attempts=attempts)
        drafting = "responseJsonSchema" in body["generationConfig"]
        # Google: "Model generated a tool call but no tools were enabled in the request". No tools
        # are ever sent with a draft, so there this is a reply without a usable draft (the host
        # rejects it and retries as for any model), not an unexplained failure.
        called_tool_in_draft = drafting and finish == "UNEXPECTED_TOOL_CALL"
        if finish in AMBIGUOUS_FINISH and not called_tool_in_draft:
            raise E.AmbiguousProviderResponse(
                f"finishReason {finish}", code=finish, attempts=attempts, evidence=evidence
            )
        texts: list[str] = []
        calls: list[ToolCallRequest] = []
        ids: list[str | None] = []
        received = (candidate.get("content") or {}).get("parts") or []
        for part in received:
            if "functionCall" in part:
                fn = part["functionCall"]
                args = fn.get("args") or {}
                calls.append(ToolCallRequest(name=str(fn.get("name", "")), arguments=args))
                if "id" in fn and not (isinstance(fn["id"], str) and fn["id"]):
                    raise E.AdapterError("function call with an unusable id", attempts=attempts)
                ids.append(fn.get("id"))
            elif "text" in part and not part.get("thought"):
                texts.append(part["text"])
        self._reply_parts = copy.deepcopy(received)
        usage_meta = data.get("usageMetadata") or {}
        usage = {
            "input_tokens": int_or_none(usage_meta.get("promptTokenCount")),
            "output_tokens": int_or_none(usage_meta.get("candidatesTokenCount")),
            "reasoning_tokens": int_or_none(usage_meta.get("thoughtsTokenCount")),
            "total_tokens": int_or_none(usage_meta.get("totalTokenCount")),
        }
        return ModelReply(
            content=redact_known("".join(texts)),
            tool_calls=tuple(calls),
            usage=usage,
            meta={
                "provider_model_version": data.get("modelVersion"),
                "response_id": data.get("responseId"),
                "finish_reason": finish,
                "http_attempts": attempts,
                "rate_limit": rate_limit_headers(response),
                "placeholder_signatures": _placeholders(body),
                "function_call_ids": ids,  # as returned; None where Gemini gave no id
                "tool_call_in_draft_stage": drafting and (called_tool_in_draft or bool(calls)),
                "transcript": {"request": body, "response": data},
            },
        )

    def _raise_for_status(self, response: httpx.Response, attempts: list[dict[str, Any]]) -> None:
        status = response.status_code
        err = error_body(response.text)
        message = str(err.get("message", ""))[:500]
        code = str(err.get("status") or status)
        kwargs = {"code": code, "status": status, "attempts": attempts, "evidence": message or None}
        if any(marker in message.lower() for marker in SIGNATURE_MARKERS):
            raise E.ThoughtSignatureStop("thought signature required", **kwargs)
        reasons = {str(d.get("reason")) for d in _error_details(err) if d.get("reason")}
        if (
            status in (401, 403, 404)
            or str(err.get("status")) in CONFIG_STATUSES
            or reasons & CONFIG_REASONS
            or "api key" in message.lower()
        ):
            raise E.ProviderConfigError(f"HTTP {status} {code}", **kwargs)
        if status == 429 and attempts_exceeded_retry_after(attempts):
            raise E.ProviderQuotaExhausted("Retry-After exceeds the permitted wait", **kwargs)
        if status == 429:
            raise E.ProviderRateLimited("rate limited after retries", **kwargs)
        if status == 408 or status >= 500:
            raise E.ProviderUnavailable(f"HTTP {status}", **kwargs)
        raise E.AmbiguousProviderResponse(f"HTTP {status}", **kwargs)
