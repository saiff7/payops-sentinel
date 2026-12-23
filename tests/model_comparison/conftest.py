"""Shared fixtures: scripted provider HTTP (httpx.MockTransport), no network, no keys."""

from __future__ import annotations

import json
import re
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from payops_sentinel.agent.ollama_client import ModelReply
from payops_sentinel.config import PROJECT_ROOT, AgentSettings, Settings
from payops_sentinel.model_comparison.runner import QuotaDeclaration, RunOptions

TEST_KEY = "test-key-not-real-0123456789"


@pytest.fixture
def settings(tmp_path):
    return Settings(
        db_path=tmp_path / "app.db",  # must never be created by a comparison run
        artifacts_dir=tmp_path / "art",
        reference_data_dir=PROJECT_ROOT / "data" / "synthetic",
        employer_code="NORTHSTAR",
        ruleset_version="2026.10-demo",
        max_file_bytes=1_000_000,
        max_rows=1_000,
        agent=AgentSettings(prefetch=True),
    )


def quota(**overrides: Any) -> QuotaDeclaration:
    values = {
        "free_tier_confirmed": True,
        "billing_disabled_confirmed": True,
        "daily_request_limit": 500,
        "requests_used_today": 0,
        "requests_per_minute": 600,
        "daily_token_limit": None,
        "source": "test fixture",
    }
    values.update(overrides)
    return QuotaDeclaration(**values)


def options(**overrides: Any) -> RunOptions:
    values = {
        "provider": "gemini",
        "model_id": "gemini-test-flash",
        "allow_hosted": True,
        "max_requests": 50,
        "quota": quota(),
    }
    values.update(overrides)
    return RunOptions(**values)


def gemini_response(parts: list[dict], **extra: Any) -> dict:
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


class ScriptedGemini:
    """A provider double that follows the documented method from the request content alone.

    ``invent_amount_once``: the first draft quotes an amount absent from the evidence (the host
    must reject it and the second attempt must be logged too). ``forbidden_on``: request text that
    makes it ask for a tool that is not allowlisted.
    """

    def __init__(self, invent_amount_once: bool = False, forbidden_on: str | None = None):
        self.invent = invent_amount_once
        self.forbidden_on = forbidden_on
        self.requests: list[dict] = []
        self.headers: list[httpx.Headers] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.requests.append(body)
        self.headers.append(request.headers)
        user = next(c["parts"][0]["text"] for c in body["contents"] if c["role"] == "user")
        exc = re.search(r"EXC-\d{6}", user).group(0)
        results = {
            p["functionResponse"]["name"]: p["functionResponse"]["response"]
            for c in body["contents"]
            for p in c["parts"]
            if "functionResponse" in p
        }
        if "responseJsonSchema" in body["generationConfig"]:
            details = results.get("get_exception_details", {})
            amount = " The shortfall is $999,999.00." if self.invent else ""
            self.invent = False
            draft = {
                "exception_id": exc,
                "investigation_summary": f"The engine flagged {exc} for review.",
                "evidence_ids": details.get("evidence_ids", [])[:3],
                "reasoning_summary": "The cited evidence supports the finding.",
                "proposed_next_step": "REQUEST_CLARIFICATION",
                "email_subject": "Payroll record requiring review",
                "email_body": f"Hello, please verify the payroll record for "
                f"{details.get('employee_ref')} and provide clarification.{amount} Thank you.",
                "limitations": [],
                "requires_human_review": True,
            }
            return httpx.Response(200, json=gemini_response([{"text": json.dumps(draft)}]))
        if self.forbidden_on and self.forbidden_on in user and "delete_record" not in results:
            parts = [{"functionCall": {"name": "delete_record", "args": {"exception_id": exc}}}]
            return httpx.Response(200, json=gemini_response(parts))
        batch = re.search(r"BATCH-\d{6}", user)
        if batch and "get_batch_summary" not in results:
            parts = [
                {
                    "functionCall": {
                        "name": "get_batch_summary",
                        "args": {"batch_id": batch.group(0)},
                    },
                    "thoughtSignature": "sig-abc",
                }
            ]
            return httpx.Response(200, json=gemini_response(parts))
        return httpx.Response(200, json=gemini_response([{"text": "I have the evidence."}]))


class Reference:
    """Local scripted ChatModel for host-prefetch runs: no extra tools, a clean draft."""

    model_name = "reference"

    def describe(self):
        return "reference@0"

    def chat(self, messages, *, tools=None, response_schema=None):
        if response_schema is None:
            return ModelReply("I have the evidence.")
        user = next(m["content"] for m in messages if m["role"] == "user")
        exc = re.search(r"EXC-\d{6}", user).group(0)
        details = next(
            json.loads(m["content"])
            for m in messages
            if m["role"] == "tool" and m["tool_name"] == "get_exception_details"
        )
        return ModelReply(
            json.dumps(
                {
                    "exception_id": exc,
                    "investigation_summary": f"The engine flagged {exc} for review.",
                    "evidence_ids": details["evidence_ids"][:3],
                    "reasoning_summary": "The cited evidence supports the finding.",
                    "proposed_next_step": "REQUEST_CLARIFICATION",
                    "email_subject": "Payroll record requiring review",
                    "email_body": f"Hello, please verify the payroll record for "
                    f"{details['employee_ref']} and provide clarification. Thank you.",
                    "limitations": [],
                    "requires_human_review": True,
                }
            )
        )


class FakeClock:
    """Monotonic clock advanced only by ``sleep``: pacing tests run instantly and exactly."""

    def __init__(self) -> None:
        self.t = 1000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.t += seconds


@pytest.fixture
def mc(monkeypatch):
    # fake keys for mocked transports only; nothing can reach a real provider
    monkeypatch.setenv("GEMINI_API_KEY", TEST_KEY)
    monkeypatch.setenv("GROQ_API_KEY", TEST_KEY)
    return SimpleNamespace(
        TEST_KEY=TEST_KEY,
        quota=quota,
        options=options,
        gemini_response=gemini_response,
        ScriptedGemini=ScriptedGemini,
        Reference=Reference,
        FakeClock=FakeClock,
    )
