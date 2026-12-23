"""API keys never reach a report, saved state, transcript, review sheet, log or the terminal.

A provider's error text can quote the key it was sent. Text is therefore redacted twice: where it
enters (decoded provider errors and model replies, before any truncation that could cut a key in
half) and again at every output. Exact values (the keys in use) are removed first; in everything
but model replies, key-shaped text is removed as a fallback.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import traceback
from typing import Any
from urllib.parse import quote

REDACTED = "[REDACTED-KEY]"
KEY_VARIABLES = ("GEMINI_API_KEY", "GROQ_API_KEY")
MIN_SECRET_LENGTH = 8  # shorter values would redact ordinary text
_KEY_SHAPED = (
    re.compile(r"AIza[0-9A-Za-z_\-]{10,}"),  # Google
    re.compile(r"\bAQ\.[0-9A-Za-z_\-]{20,}"),  # Google, newer format
    re.compile(r"gsk_[0-9A-Za-z_\-]{10,}"),  # Groq
    re.compile(r"(?i)(?<=bearer )[0-9A-Za-z._~+/=\-]{8,}"),
    re.compile(
        r"(?i)(?<=api_key:)(?!\[REDACTED)[^\s\"'\\,;)}\]]{8,}"
    ),  # Google: Consumer 'api_key:...'
)
_registered: set[str] = set()


def register_secret(value: str) -> None:
    """Called by the adapters with the key they use (it may not come from the environment)."""
    if len(value) >= MIN_SECRET_LENGTH:
        _registered.add(value)


def _secrets() -> list[str]:
    values = _registered | {os.environ.get(name, "").strip() for name in KEY_VARIABLES}
    forms = {f for v in values for f in (v, quote(v, safe=""), json.dumps(v)[1:-1])}
    return sorted((f for f in forms if len(f) >= MIN_SECRET_LENGTH), key=len, reverse=True)


def redact_known(text: str) -> str:
    """Only the keys in use. For model replies: key-shaped guesses could alter a genuine draft."""
    for secret in _secrets():
        text = text.replace(secret, REDACTED)
    return text


def redact(text: str) -> str:
    """Safe on plain text and on serialized JSON (replacements never touch quotes)."""
    text = redact_known(text)
    for pattern in _KEY_SHAPED:
        text = pattern.sub(REDACTED, text)
    return text


def redact_tree(value: Any) -> Any:
    """``redact`` on every string of a decoded JSON value, keys included."""
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, list):
        return [redact_tree(v) for v in value]
    if isinstance(value, dict):
        return {redact(k): redact_tree(v) for k, v in value.items()}
    return value


class RedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))  # includes any traceback


def redacting_excepthook(kind: type[BaseException], exc: BaseException, tb: Any) -> None:
    print(redact("".join(traceback.format_exception(kind, exc, tb))), file=sys.stderr, end="")
