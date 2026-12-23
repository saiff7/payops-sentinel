"""Hosted ``ChatModel`` adapters. They translate messages and replies only; they never execute
tools, never decide whether output is acceptable and never retry on content."""

from __future__ import annotations

import json
from typing import Any

from payops_sentinel.model_comparison.key_redaction import redact_tree


def int_or_none(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def error_body(text: str) -> dict[str, Any]:
    """The provider's error object. Keys are removed after decoding (JSON may escape characters of
    a key) and before anything can truncate or store the text."""
    try:
        data = json.loads(text)
    except ValueError:
        return {}
    err = data.get("error") if isinstance(data, dict) else None
    return redact_tree(err) if isinstance(err, dict) else {}
