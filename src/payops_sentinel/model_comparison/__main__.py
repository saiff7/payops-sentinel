"""Evaluation-only model comparison CLI (never part of the application).

Local baseline (no network):
  uv run python -m payops_sentinel.model_comparison run --provider ollama

Hosted (synthetic golden cases only; every flag is required):
  GEMINI_API_KEY=... uv run python -m payops_sentinel.model_comparison run --provider gemini \\
      --model <id> --allow-hosted --confirm-free-tier --confirm-billing-disabled \\
      --daily-request-limit N --requests-used-today N --rpm N --quota-source "AI Studio, <date>" \\
      --max-requests N [--daily-token-limit N --tpm N] [--cases ...] [--resume CMP-...]
"""

from __future__ import annotations

import argparse
import logging
import sys
from typing import TextIO

from payops_sentinel.model_comparison.key_redaction import (
    RedactingFormatter,
    redact,
    redacting_excepthook,
)
from payops_sentinel.model_comparison.runner import (
    PROVIDERS,
    QuotaDeclaration,
    RunOptions,
    RunRefused,
    run_comparison,
)


def say(text: str, file: TextIO | None = None) -> None:
    print(redact(text), file=file or sys.stdout)


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m payops_sentinel.model_comparison")
    sub = p.add_subparsers(dest="command", required=True)
    r = sub.add_parser("run", help="run golden cases against one model")
    r.add_argument("--provider", required=True, choices=sorted(PROVIDERS))
    r.add_argument("--model")
    r.add_argument("--cases", help="comma-separated case ids (smoke test; always partial)")
    r.add_argument("--resume", help="continue a run (only unrun / infrastructure-failed cases)")
    r.add_argument("--allow-hosted", action="store_true")
    r.add_argument("--confirm-free-tier", action="store_true")
    r.add_argument("--confirm-billing-disabled", action="store_true")
    r.add_argument("--daily-request-limit", type=int)
    r.add_argument("--requests-used-today", type=int)
    r.add_argument("--rpm", type=int, help="requests per minute allowed (pacing)")
    r.add_argument("--daily-token-limit", type=int, help="tokens still available today")
    r.add_argument("--tpm", type=int, help="tokens per minute allowed (token pacing)")
    r.add_argument(
        "--output-token-reservation",
        type=int,
        default=2000,
        help="tokens reserved per request for the reply (usage is only known afterwards)",
    )
    r.add_argument("--quota-source", default="")
    r.add_argument("--max-requests", type=int, help="hard cap on HTTP attempts (retries included)")
    r.add_argument("--temperature", type=float, default=0.0)
    r.add_argument("--seed", type=int, default=7)
    r.add_argument("--gemini-thinking-level", choices=["MINIMAL", "LOW", "MEDIUM", "HIGH"])
    r.add_argument("--gemini-schema-mode", choices=["as-is", "const-to-enum"], default="as-is")
    r.add_argument(
        "--gemini-unsigned-prefetch-calls",
        choices=["stop", "placeholder"],
        default="stop",
        help="placeholder: use Google's documented dummy signature on host-prefetched calls "
        "(a last resort that may reduce performance; the run is labelled compatibility-adjusted)",
    )
    r.add_argument("--groq-reasoning-effort", choices=["low", "medium", "high"])
    r.add_argument("--groq-strict-schema", action="store_true")
    return p


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(RedactingFormatter("%(levelname)s %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[handler])
    logging.getLogger("httpx").setLevel(logging.WARNING)
    quota = None
    if args.provider != "ollama":
        quota = QuotaDeclaration(
            free_tier_confirmed=args.confirm_free_tier,
            billing_disabled_confirmed=args.confirm_billing_disabled,
            daily_request_limit=args.daily_request_limit,
            requests_used_today=args.requests_used_today,
            requests_per_minute=args.rpm,
            daily_token_limit=args.daily_token_limit,
            tokens_per_minute=args.tpm,
            source=args.quota_source,
        )
    options = RunOptions(
        provider=args.provider,
        model_id=args.model,
        allow_hosted=args.allow_hosted,
        max_requests=args.max_requests,
        case_ids=tuple(c for c in (args.cases or "").split(",") if c),
        resume=args.resume,
        temperature=args.temperature,
        seed=args.seed,
        gemini_thinking_level=args.gemini_thinking_level,
        gemini_schema_mode=args.gemini_schema_mode,
        gemini_unsigned_prefetch_calls=args.gemini_unsigned_prefetch_calls,
        groq_reasoning_effort=args.groq_reasoning_effort,
        groq_strict_schema=args.groq_strict_schema,
        output_token_reservation=args.output_token_reservation,
        quota=quota,
    )
    try:
        path, report, warnings = run_comparison(options)
    except RunRefused as exc:
        say(f"REFUSED (nothing sent): {exc}", file=sys.stderr)
        return 2
    for w in warnings:
        say(f"WARNING: {w}", file=sys.stderr)
    meta = report.run_metadata
    say(
        f"{meta['run_id']} {report.evaluation_id} model={report.model_version} "
        f"partial={report.partial}"
    )
    if meta["comparability"]["status"] == "compatibility-adjusted":
        say("  COMPATIBILITY-ADJUSTED: " + meta["comparability"]["interpretation"])
    say(f"  classes={meta['case_classes']}")
    if meta["provider_rejections"]["requests"]:
        say(f"  provider_rejections={meta['provider_rejections']}")
    say(f"  release_gate={'PASSED' if report.passed else 'NOT PASSED'} metrics={report.metrics}")
    say(f"  operational={meta['operational']}")
    for seg in meta["segments"]:
        if seg.get("aborted"):
            say(f"  STOPPED: {seg['aborted']}")
    say(f"report: {path}")
    review = meta["manual_review"]
    say(
        f"manual review: {review['status']} ({len(review['pending'])} pending); record verdicts "
        f"in {review['verdicts_file']}"
    )
    return 0


if __name__ == "__main__":
    sys.excepthook = redacting_excepthook
    raise SystemExit(main())
