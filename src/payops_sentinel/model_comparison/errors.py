"""Typed provider failures.

All subclass ``ModelUnavailableError`` so the unchanged orchestrator fails closed (manual review)
exactly as it does for a local Ollama failure. The ``kind`` lets the comparison runner separate
infrastructure problems from model behaviour; it never changes how a case is scored.
"""

from __future__ import annotations

from typing import Any

from payops_sentinel.agent.ollama_client import ModelUnavailableError
from payops_sentinel.model_comparison.key_redaction import redact

# kind values
PROVIDER = "provider"  # rate limit, 5xx, network, timeout, provider capacity
CONFIGURATION = "configuration"  # credentials, unknown model, permission: abort the run
ADAPTER = "adapter"  # our request translation or response parsing failed
POLICY = "provider_policy"  # the provider refused or filtered content
BUDGET = "budget"  # our own request/token cap: nothing was sent
UNKNOWN = "unknown"  # ambiguous (e.g. an unexplained HTTP 400): needs evidence before attribution


class ProviderError(ModelUnavailableError):
    kind = UNKNOWN
    abort_run = False  # True: continuing would only repeat the same failure

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        status: int | None = None,
        attempts: list[dict[str, Any]] | None = None,
        evidence: str | None = None,
    ) -> None:
        super().__init__(redact(message))
        self.code = redact(code) if code is not None else None
        self.status = status
        self.attempts = attempts or []
        self.evidence = (
            redact(evidence) if evidence is not None else None
        )  # short provider error excerpt (never headers or keys)
        self.transcript: dict[str, Any] | None = None  # request body (no headers), set by adapters


class ProviderUnavailable(ProviderError):
    kind = PROVIDER


class ProviderRateLimited(ProviderError):
    kind = PROVIDER


class ProviderTimeout(ProviderError):
    kind = PROVIDER


class ProviderQuotaExhausted(ProviderRateLimited):
    """The provider asked us to wait longer than the permitted maximum: stop, do not retry."""

    abort_run = True


class ProviderConfigError(ProviderError):
    kind = CONFIGURATION
    abort_run = True


class AdapterError(ProviderError):
    kind = ADAPTER


class ThoughtSignatureStop(AdapterError):
    """Gemini rejected a function call without a thought signature. Always stops the run; only the
    explicit, labelled ``unsigned_prefetch_calls="placeholder"`` setting signs prefetched calls."""

    abort_run = True


class HistoryAmbiguityStop(AdapterError):
    """The conversation no longer shows who made each tool call, so a genuine Gemini call could be
    mistaken for a host-prefetched one (or the reverse). Nothing is sent and the run stops."""

    abort_run = True


class ProviderPolicyBlock(ProviderError):
    kind = POLICY


class AmbiguousProviderResponse(ProviderError):
    kind = UNKNOWN


class BudgetExhausted(ProviderError):
    kind = BUDGET
    abort_run = True
