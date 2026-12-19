# Changelog

All notable changes to this project are listed here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses semantic versioning.

## 1.0.0 - 2026-12-18

Grows the beta's first slice into most of the design plan. Databases from 0.1.0b0 upgrade in place.

### Added

- **Compiler afc-2:** `condition` nodes with a bounded, typed expression language; `when`
  guards; deterministic `merge` nodes; several `end` nodes; new codes `CONDITION_INVALID` and
  `GUARD_INVALID`; version diffs.
- **Engine:** branches that skip the side not taken, pause and resume, fork at a node reusing
  earlier steps, wall-time limits, checkpoints, and projections rebuilt from the journal.
- **Templates:** `issue_triage` (condition-routed escalation) and `structured_data_review`
  (JSON datasets), plus the `eval_merge` variant.
- **Tools:** `check_rows`, `calc`, `recall_memory`, and a bundled MCP server over stdio
  (`mcp.glossary_lookup`, `mcp.word_stats`) with pinned schema digests and fail-closed handling.
- **Memory:** opt-in workspace memory with FTS5 search, expiry, "remember this run" and
  deletion with tombstones.
- **Evaluation v2:** 60-case synthetic corpus, dev and frozen holdout splits with a digest
  lock, three variants, failure taxonomy, Wilson intervals, paired bootstrap, and a chart script.
- **Portability:** run export bundles and offline verification, backup, verified restore,
  retention with a dry run.
- **Accounts:** password sign-in (scrypt), sessions with CSRF tokens, four roles, members admin,
  audit log, `user` and `passwd` commands.
- **Web workbench:** nine pages (overview, runs with graph, budgets, waterfall and live SSE
  journal, approvals, workflows with editor, drafts and diffs, inputs, memory, evaluation,
  tools and MCP, admin) under a strict CSP.
- **API:** about 50 routes, idempotent run starts, SSE resume with `Last-Event-ID`, `/readyz`,
  Prometheus `/metrics`.
- **CLI:** `seed`, `doctor`, `migrate`, `pause`, `fork`, `trace`, `checkpoint`, `memory`,
  `export`, `verify-bundle`, `backup`, `restore`, `retention`, `eval`, `mcp`, `user`, `passwd`;
  the demo grew from 10 to 17 parts.
- **Packaging:** Dockerfile (non-root, read-only, health check), Docker Compose with an optional
  Ollama profile, `.env.example`, Makefile, GitHub Actions CI (ruff, tests on Python 3.11 to
  3.13, demo, API smoke test, Docker build and run).
- **Docs:** rewritten README with screenshots and an evaluation chart, plus architecture,
  workflow, API, evaluation and operations guides and a threat model in SECURITY.md.
- **Tests:** from 66 to 269.

### Fixed

- A beta database without a `meta` table was reported as schema 0 instead of 1.
- `agentfoundry status` on an unknown run crashed instead of printing a clear error.
- An empty `AF_OLLAMA_URL` no longer breaks the Ollama adapter.

## 0.1.0b0

First beta of AgentFoundry.

- Typed workflow compiler with canonical IR, digests and stable diagnostics
- Durable SQLite scheduler with leases, epochs, retries and crash recovery
- Planner → foreach → join → reviewer → approval → publish workflow, plus a single-agent baseline
- Policy broker, intent-bound approvals, effect receipts with reconcile by digest
- Hash-chained journal, offline replay with first divergence
- Evaluation harness with Wilson and paired bootstrap intervals
- CLI, ten-part demo, local web workbench and JSON API
- Scripted, Ollama, OpenAI-compatible and recorded model adapters
