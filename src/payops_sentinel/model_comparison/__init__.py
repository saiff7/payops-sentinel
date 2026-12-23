"""Evaluation-only model comparison (local Ollama baseline and hosted providers).

Isolation contract (enforced by tests/model_comparison/test_isolation.py):

- The application (UI, CLI, agent, review, MCP server, storage, operations) never imports this
  package; hosted inference exists only behind ``python -m payops_sentinel.model_comparison``.
- Hosted providers need ``--allow-hosted``, an API key in the environment, operator-attested free
  tier with billing disabled, declared quota and a hard request cap checked before every send.
- Only the committed synthetic golden dataset is evaluated, against a temporary database; the
  application database and its Governance/readiness records are never touched.
- Every model-requested tool call still goes through the unchanged orchestrator, host guardrails
  and the read-only MCP server.
"""
