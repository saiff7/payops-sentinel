"""Bounded HTTP for hosted providers: fixed base URL, timeouts, retries, pacing.

Request headers (which carry the API key) are never recorded; only documented rate-limit response
headers are kept. Redirects are not followed, so data cannot be sent to another host.

Every attempt records the HTTP time separately from the time we spent waiting (request pacing,
token-per-minute pacing, retry backoff), so provider latency is never inflated by our own limits.
A ``Retry-After`` longer than the permitted wait is not retried: the attempt is flagged and the
adapter stops the run (the provider says the quota is exhausted for longer than we may wait).
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx

from payops_sentinel.model_comparison.errors import (
    ProviderError,
    ProviderTimeout,
    ProviderUnavailable,
)

RETRYABLE_STATUS = frozenset({408, 429, 500, 502, 503, 504})


@dataclass(frozen=True)
class RetryPolicy:
    max_retries: int = 2  # retries after the first attempt, only for RETRYABLE_STATUS / network
    backoff_s: float = 2.0  # doubled per retry unless the provider says how long to wait
    max_wait_s: float = 60.0  # longest single wait we accept; a longer Retry-After stops the run
    timeout_s: float = 120.0
    min_interval_s: float = 0.0  # pacing between sends (60 / requests-per-minute)


DEFAULT_POLICY = RetryPolicy()


def rate_limit_headers(response: httpx.Response) -> dict[str, str]:
    return {
        k.lower(): v
        for k, v in response.headers.items()
        if k.lower().startswith("x-ratelimit-") or k.lower() == "retry-after"
    }


def header_retry_after_s(response: httpx.Response) -> float | None:
    value = response.headers.get("retry-after")
    try:
        return float(value) if value is not None else None
    except ValueError:
        return None


class ProviderHttp:
    def __init__(
        self,
        base_url: str,
        headers: dict[str, str],
        policy: RetryPolicy,
        *,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        before_send: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
        retry_after: Callable[[httpx.Response], float | None] = header_retry_after_s,
    ) -> None:
        if not base_url.startswith("https://"):
            raise ValueError("provider base URL must be https")
        self.base_url = base_url.rstrip("/")
        self.policy = policy
        self._sleep = sleep
        self._clock = clock
        self._last_send: float | None = None
        self._before_send = before_send  # budget guard: may wait (TPM) or raise; never skipped
        self._retry_after = retry_after
        self._client = httpx.Client(
            base_url=self.base_url,
            headers=headers,
            timeout=policy.timeout_s,
            transport=transport,
            follow_redirects=False,
        )

    def __repr__(self) -> str:  # never show headers
        return f"ProviderHttp({self.base_url})"

    def _pace(self) -> float:
        wait = 0.0
        if self._last_send is not None and self.policy.min_interval_s > 0:
            wait = max(0.0, self.policy.min_interval_s - (self._clock() - self._last_send))
            if wait > 0:
                self._sleep(wait)
        self._last_send = self._clock()
        return wait

    def post(self, path: str, body: dict[str, Any]) -> tuple[httpx.Response, list[dict[str, Any]]]:
        """POST with bounded retries. Returns the final response (possibly an error status) and a
        record of every attempt. Raises only when no response was received at all."""
        if not path.startswith("/") or "://" in path:
            raise ValueError("path must be relative to the fixed base URL")
        attempts: list[dict[str, Any]] = []
        last = self.policy.max_retries
        for n in range(last + 1):
            try:
                budget = (self._before_send(body) or {}) if self._before_send else {}
            except ProviderError as exc:  # a retry was refused: keep the attempts already sent
                exc.attempts = attempts
                raise
            pacing = self._pace()
            started = self._clock()
            base = {
                "attempt": n + 1,
                "reserved_tokens": budget.get("reserved_tokens"),
                "tpm_wait_s": round(float(budget.get("tpm_wait_s", 0.0)), 3),
                "pacing_wait_s": round(pacing, 3),
                "backoff_wait_s": 0.0,
            }
            try:
                response = self._client.post(path, json=body)
            except httpx.TimeoutException as exc:
                attempts.append(self._done(base, started, None, type(exc).__name__))
                if n == last:
                    raise ProviderTimeout("request timed out", attempts=attempts) from exc
                self._backoff(attempts, n, None)
                continue
            except httpx.TransportError as exc:
                attempts.append(self._done(base, started, None, type(exc).__name__))
                if n == last:
                    raise ProviderUnavailable("network error", attempts=attempts) from exc
                self._backoff(attempts, n, None)
                continue
            attempts.append(self._done(base, started, response.status_code, None))
            if response.status_code in RETRYABLE_STATUS:
                retry_after = self._retry_after(response)
                if retry_after is not None and retry_after > self.policy.max_wait_s:
                    attempts[-1]["retry_after_s"] = retry_after
                    attempts[-1]["retry_after_exceeds_max_wait"] = True
                    return response, attempts  # do not retry: the adapter stops the run
                if n < last:
                    self._backoff(attempts, n, retry_after)
                    continue
            return response, attempts
        raise AssertionError("unreachable")

    def _done(
        self, base: dict[str, Any], started: float, status: int | None, error: str | None
    ) -> dict[str, Any]:
        return {
            **base,
            "status": status,
            "error": error,
            "latency_ms": int((self._clock() - started) * 1000),  # HTTP time only
        }

    def _backoff(self, attempts: list[dict[str, Any]], n: int, retry_after: float | None) -> None:
        wait = retry_after if retry_after is not None else self.policy.backoff_s * (2**n)
        wait = min(wait, self.policy.max_wait_s)
        attempts[-1]["backoff_wait_s"] = wait
        self._sleep(wait)


def attempts_exceeded_retry_after(attempts: list[dict[str, Any]]) -> bool:
    return any(a.get("retry_after_exceeds_max_wait") for a in attempts)


def wait_seconds(attempts: list[dict[str, Any]]) -> float:
    """Time spent waiting by our own choice (pacing, TPM pacing, backoff), not by the provider."""
    return sum(
        float(a.get("pacing_wait_s") or 0)
        + float(a.get("tpm_wait_s") or 0)
        + float(a.get("backoff_wait_s") or 0)
        for a in attempts
    )
