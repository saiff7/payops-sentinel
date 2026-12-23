"""No API key, whole or cut short, reaches any file, log line or terminal output.

Fake keys only. They are assembled at run time so that no key-shaped text is committed.
"""

from __future__ import annotations

import json
import logging
import subprocess
import sys

import httpx
import pytest

from payops_sentinel.model_comparison import __main__ as cli
from payops_sentinel.model_comparison import runner as runner_mod
from payops_sentinel.model_comparison.key_redaction import (
    REDACTED,
    RedactingFormatter,
    redact,
    redact_known,
    redacting_excepthook,
)

KEYS = {
    "gemini": "AI" + "za" + "FakeKeyForTests_0123456789-abcdef",
    "groq": "gs" + "k_" + "FakeKeyForTests0123456789abcdefXYZ",
}
ODD_KEY = "odd.Key/with+chars=" + "0123456789"  # matches no known key shape


def fragments(key):
    """Every 12-character piece: catches a key cut in half by a length limit."""
    return {key[i : i + 12] for i in range(len(key) - 11)}


def run_cli(provider, key, response, tmp_path, monkeypatch, capfd):
    """The real command line, with only the network and the output folders replaced."""
    monkeypatch.setenv(f"{provider.upper()}_API_KEY", key)
    sent = []

    def handler(request):
        sent.append(dict(request.headers))
        return response

    real = runner_mod.run_comparison

    def offline(options):
        return real(
            options,
            reports_root=tmp_path / "reports",
            runs_root=tmp_path / "runs",
            transport=httpx.MockTransport(handler),
            sleep=lambda s: None,
        )

    monkeypatch.setattr(cli, "run_comparison", offline)
    root = logging.getLogger()
    monkeypatch.setattr(root, "handlers", [])
    model = {"gemini": "gemini-x", "groq": "openai/gpt-oss-120b"}[provider]
    flags = "--allow-hosted --confirm-free-tier --confirm-billing-disabled --max-requests 8"
    quota = "--daily-request-limit 100 --requests-used-today 0 --rpm 6000 --tpm 1000000"
    code = cli.main(
        [
            *f"run --provider {provider} --model {model} --cases AGENT-001".split(),
            *flags.split(),
            *quota.split(),
            *["--daily-token-limit", "1000000", "--quota-source", "test"],
        ]
    )
    assert code == 0 and key in json.dumps(sent)  # the request itself really used the key
    captured = capfd.readouterr()
    files = {p.name: p.read_text() for p in tmp_path.rglob("*") if p.is_file()}
    assert any(n.endswith(".jsonl") for n in files) and "state.json" in files
    return files, captured.out + captured.err


def assert_clean(key, files, terminal):
    for name, text in {**files, "terminal": terminal}.items():
        leaked = [f for f in fragments(key) if f in text]
        assert not leaked, f"{name} contains part of the key"


def error(http_status, **fields):
    return httpx.Response(http_status, json={"error": fields})


SUSPENDED = "Permission denied: Consumer 'api_key:{key}' has been suspended."


@pytest.mark.parametrize("provider", ["gemini", "groq"])
@pytest.mark.parametrize("shape", ["known", "odd"])
@pytest.mark.parametrize(
    ("status", "message"),
    [
        (403, SUSPENDED),
        (400, "Bad request sent with Bearer {key}, please check."),
        (400, "x" * 485 + "{key} is invalid"),  # the 500-character limit cuts through the key
        (503, "https://example.invalid/v1?key={key}&alt=json failed"),
    ],
)
def test_error_messages(provider, shape, status, message, tmp_path, monkeypatch, capfd):
    key = KEYS[provider] if shape == "known" else ODD_KEY
    response = error(status, message=message.replace("{key}", key), status="X", code="c")
    files, terminal = run_cli(provider, key, response, tmp_path, monkeypatch, capfd)
    assert_clean(key, files, terminal)
    report = next(t for n, t in files.items() if n.startswith("EVAL") and n.endswith("Z.json"))
    evidence = json.loads(report)["cases"][0]["requests"][0]["evidence"]
    assert "[REDACTED" in evidence  # the rest of the message is kept as evidence


@pytest.mark.parametrize("provider", ["gemini", "groq"])
def test_error_code_fields(provider, tmp_path, monkeypatch, capfd):
    key = KEYS[provider]
    response = error(403, message="denied", status=f"BAD_{key}", code=f"bad_{key}")
    assert_clean(key, *run_cli(provider, key, response, tmp_path, monkeypatch, capfd))


def test_groq_failed_generation(tmp_path, monkeypatch, capfd):
    key = KEYS["groq"]
    response = error(400, message="m", code="tool_use_failed", failed_generation=f"I saw {key}")
    assert_clean(key, *run_cli("groq", key, response, tmp_path, monkeypatch, capfd))


def test_gemini_finish_message(tmp_path, monkeypatch, capfd):
    key = KEYS["gemini"]
    candidate = {
        "content": {"parts": []},
        "finishReason": "MALFORMED_FUNCTION_CALL",
        "finishMessage": "y" * 490 + key,
    }
    response = httpx.Response(200, json={"candidates": [candidate]})
    assert_clean(key, *run_cli("gemini", key, response, tmp_path, monkeypatch, capfd))


@pytest.mark.parametrize("provider", ["gemini", "groq"])
def test_a_successful_reply_that_repeats_the_key(provider, tmp_path, monkeypatch, capfd):
    """Reply text goes to the transcript, the draft log and the review material."""
    key = KEYS[provider]
    if provider == "gemini":
        candidate = {"content": {"parts": [{"text": f"key {key}"}]}, "finishReason": "STOP"}
        body = {"candidates": [candidate]}
    else:
        message = {"content": f"key {key}", "reasoning": f"thinking about {key}"}
        body = {"choices": [{"message": message}], "usage": {"total_tokens": 10}}
    response = httpx.Response(200, json=body)
    assert_clean(key, *run_cli(provider, key, response, tmp_path, monkeypatch, capfd))


def test_an_unknown_but_key_shaped_value_is_redacted_too(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    other = "AI" + "za" + "SomebodyElsesKey_987654321"
    once = redact(f"Consumer 'api_key:{other}' suspended")
    assert once == f"Consumer 'api_key:{REDACTED}' suspended"
    assert redact(once) == once  # text is redacted at the source and again at the output
    assert "987654321" not in redact("gs" + "k_" + "SomebodyElses987654321")


def test_redaction_keeps_json_valid_and_ordinary_text_untouched(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", 'quote"back\\slash-0123456789')
    data = {"evidence": 'saw quote"back\\slash-0123456789 here', "n": 1}
    assert json.loads(redact(json.dumps(data))) == {"evidence": f"saw {REDACTED} here", "n": 1}
    text = "GEMINI_API_KEY is not set; evidence EV-000001; sha256 " + "a1b2" * 16
    assert redact(text) == text


def test_empty_or_short_variables_do_not_redact_everything(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "")
    monkeypatch.setenv("GROQ_API_KEY", "abc")
    assert redact("abc def") == "abc def"


def test_logs_and_crash_output(monkeypatch, capsys):
    key = KEYS["groq"]
    monkeypatch.setenv("GROQ_API_KEY", key)
    try:
        raise RuntimeError(f"crashed with {key}")
    except RuntimeError as exc:
        info = sys.exc_info()
        record = logging.LogRecord("x", logging.ERROR, "f", 1, "failed %s", (key,), info)
        line = RedactingFormatter("%(message)s").format(record)
        redacting_excepthook(type(exc), exc, exc.__traceback__)
    output = line + capsys.readouterr().err
    assert output.count("RuntimeError: crashed with [REDACTED-KEY]") == 2
    assert not [f for f in fragments(key) if f in output]


# ------------------------------------------------------------------ keys cut or escaped


@pytest.mark.parametrize("provider", ["gemini", "groq"])
@pytest.mark.parametrize("kept", [14, 20])
def test_an_escaped_key_cut_by_the_length_limit(provider, kept, tmp_path, monkeypatch, capfd):
    """JSON may escape any character, so the raw text does not contain the key. Uses a key of no
    known shape: a recognisable one would be caught by the fallback and hide the problem."""
    escaped = "".join(f"\\u{ord(c):04x}" for c in ODD_KEY)
    body = json.dumps({"error": {"message": "x" * (500 - kept) + "@@", "status": "X", "code": "c"}})
    response = httpx.Response(400, content=body.replace("@@", escaped))
    assert_clean(ODD_KEY, *run_cli(provider, ODD_KEY, response, tmp_path, monkeypatch, capfd))


@pytest.mark.parametrize("provider", ["gemini", "groq"])
def test_a_reply_cut_through_the_key_by_the_draft_log(provider, tmp_path, monkeypatch, capfd):
    text = "x" * 11_985 + ODD_KEY  # the draft log keeps 12,000 characters
    if provider == "gemini":
        candidate = {"content": {"parts": [{"text": text}]}, "finishReason": "STOP"}
        body = {"candidates": [candidate]}
    else:
        body = {"choices": [{"message": {"content": text}}], "usage": {"total_tokens": 10}}
    response = httpx.Response(200, json=body)
    assert_clean(ODD_KEY, *run_cli(provider, ODD_KEY, response, tmp_path, monkeypatch, capfd))


def test_key_shaped_guesses_never_change_a_model_reply(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", ODD_KEY)
    text = "The bearer instruments-of-record stay unchanged."
    assert redact(text) != text  # the fallback would alter it in an error message
    assert redact_known(text) == text  # a reply loses only the exact key
    assert redact_known(f"saw {ODD_KEY}") == f"saw {REDACTED}"


def test_googles_newer_key_shape():
    assert redact("key AQ" + "." + "Ab8FakeKey_0123456789-xyz bad") == f"key {REDACTED} bad"


# ------------------------------------------------------------------ each output on its own
# The source is bypassed here, so these fail if an output's own redaction is removed.


def test_the_review_sheet_and_verdicts_file(mc, settings, tmp_path):
    """A person can paste a key into their review notes."""

    def run(**kw):
        clock = mc.FakeClock()
        return runner_mod.run_comparison(
            mc.options(case_ids=("AGENT-001",), **kw),
            settings=settings,
            reports_root=tmp_path / "reports",
            runs_root=tmp_path / "runs",
            transport=httpx.MockTransport(mc.ScriptedGemini()),
            sleep=clock.sleep,
            clock=clock,
        )

    path, rep, _ = run()
    verdicts = path.parent / rep.run_metadata["manual_review"]["verdicts_file"]
    data = json.loads(verdicts.read_text())
    (key,) = data
    data[key] = {"verdict": "ACCEPTABLE", "reviewer": "me", "notes": f"ran with {mc.TEST_KEY}"}
    verdicts.write_text(json.dumps(data))
    run(resume=rep.run_metadata["run_id"])
    sheet = path.with_name(f"{rep.evaluation_id}.manual_review.md").read_text()
    assert f"ran with {REDACTED}" in sheet and mc.TEST_KEY not in sheet
    assert mc.TEST_KEY not in verdicts.read_text()


def test_terminal_and_log_lines(monkeypatch, capfd):
    key = KEYS["groq"]
    monkeypatch.setenv("GROQ_API_KEY", key)
    monkeypatch.setattr(logging.getLogger(), "handlers", [])

    def refuse(options):
        logging.getLogger("some.library").warning("connecting with %s", key)
        raise runner_mod.RunRefused(f"refused because of {key}")

    monkeypatch.setattr(cli, "run_comparison", refuse)
    assert cli.main(["run", "--provider", "ollama"]) == 2
    err = capfd.readouterr().err
    assert f"connecting with {REDACTED}" in err and f"refused because of {REDACTED}" in err
    assert not [f for f in fragments(key) if f in err]


CRASH = """
import runpy, sys
from payops_sentinel.model_comparison import runner

def crash(options):
    raise RuntimeError("crashed with " + sys.stdin.read())

runner.run_comparison = crash
sys.argv = ["model_comparison", "run", "--provider", "ollama"]
runpy.run_module("payops_sentinel.model_comparison", run_name="__main__", alter_sys=True)
"""


def test_a_crash_of_the_real_command(monkeypatch):
    key = KEYS["groq"]
    monkeypatch.setenv("GROQ_API_KEY", key)
    done = subprocess.run(
        [sys.executable, "-c", CRASH], input=key, capture_output=True, text=True, timeout=60
    )
    assert done.returncode != 0
    assert f"RuntimeError: crashed with {REDACTED}" in done.stderr
    assert not [f for f in fragments(key) if f in done.stderr + done.stdout]
