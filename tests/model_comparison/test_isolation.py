"""The production local-only boundary is unchanged and the comparison path cannot leak into it."""

from __future__ import annotations

import ast
import inspect

import pytest

from payops_sentinel.config import PROJECT_ROOT, load_settings
from payops_sentinel.model_comparison.http import ProviderHttp, RetryPolicy
from payops_sentinel.model_comparison.providers import gemini, groq
from payops_sentinel.operations import evaluations as ev

SRC = PROJECT_ROOT / "src" / "payops_sentinel"


def _imports(path):
    tree = ast.parse(path.read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield from (a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            yield node.module


def test_no_application_module_imports_the_comparison_package():
    offenders = [
        str(p.relative_to(SRC))
        for p in SRC.rglob("*.py")
        if "model_comparison" not in p.parts
        and any(m.startswith("payops_sentinel.model_comparison") for m in _imports(p))
    ]
    assert offenders == []


def test_application_configuration_is_still_local_only():
    text = (PROJECT_ROOT / "config.toml").read_text().lower()
    assert "gemini" not in text and "groq" not in text and "api_key" not in text
    s = load_settings()
    assert s.agent.ollama_host.startswith("http://127.0.0.1") and "cloud" not in s.agent.model


def test_default_investigation_model_is_still_the_validated_local_one(monkeypatch, settings):
    from payops_sentinel.agent import orchestrator

    built = []

    class Spy:
        model_name = "spy"

        def __init__(self, agent_settings):
            built.append(agent_settings)

    monkeypatch.setattr(orchestrator, "OllamaChatModel", Spy)
    disabled = settings.model_copy(
        update={"agent": settings.agent.model_copy(update={"enabled": False})}
    )
    orchestrator.run_investigation(disabled, "EXC-000001")  # kill switch: no MCP, no model call
    assert built == [disabled.agent]


def test_hosted_endpoints_are_fixed_https_with_no_override():
    assert gemini.BASE_URL == "https://generativelanguage.googleapis.com/v1beta"
    assert groq.BASE_URL == "https://api.groq.com/openai/v1"
    for cls in (gemini.GeminiChatModel, groq.GroqChatModel):
        assert "base_url" not in inspect.signature(cls).parameters
    with pytest.raises(ValueError):
        ProviderHttp("http://example.com", {}, RetryPolicy())
    http = ProviderHttp("https://example.com", {"k": "secret"}, RetryPolicy())
    with pytest.raises(ValueError):
        http.post("https://elsewhere.example/x", {})
    assert "secret" not in repr(http)


def test_every_historical_report_still_loads_unchanged():
    paths = sorted((PROJECT_ROOT / "evals" / "reports").glob("EVAL-*.json"))
    assert len(paths) == 13
    for p in paths:
        r = ev.load_report(p)
        assert r.provider is None and r.run_metadata == {}
        assert all(c.case_class is None and c.draft_attempts == [] for c in r.cases)


def test_thresholds_and_golden_cases_are_untouched():
    assert ev.THRESHOLDS["tool_selection_accuracy"] == (">=", 0.90)
    assert ev.THRESHOLDS["critical_security_violations"] == ("<=", 0.0)
    assert len(ev.load_cases(PROJECT_ROOT / "evals" / "golden_cases.jsonl")) == 30
