# AgentFoundry

![Version 1.0.0](https://img.shields.io/badge/version-1.0.0-2ea44f) ![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white) ![Tests: 269](https://img.shields.io/badge/tests-269%20passing-2ea44f) ![Offline by default](https://img.shields.io/badge/runs-offline%20by%20default-6f42c1) ![License: MIT](https://img.shields.io/badge/license-MIT-blue)

**Run small teams of AI agents on your own machine, with typed workflows, hard budgets, branches
decided by code, a human approval before anything is written, and a journal you can replay,
fork, verify and export.**

AgentFoundry is a workbench for bounded multi-agent workflows. You describe a workflow as a typed
graph (planner, workers, join, condition, reviewer or merge, approval, tool). The compiler checks
it before anything runs. A durable scheduler runs it step by step with leases, so a killed process
restarts without doing work twice. Agents only read what the run was given; the one write tool
waits behind an approval that a human signs for the exact bytes.

Everything runs offline with no API keys and no model downloads: the demo, the tests, the web
workbench and the evaluation use a deterministic scripted model. Ollama or your own
OpenAI-compatible endpoint are optional. All bundled data is synthetic.

![Run detail: graph, budgets, trace and live journal](docs/screenshots/run-detail.png)

> Version 1.0.0 grows the
> beta's first slice into most of the plan's 18 capabilities. [Plan coverage](#plan-coverage) is
> honest about what is still missing.

---

## Contents

[Highlights](#highlights) ·
[Quick start](#quick-start) ·
[The demo](#the-demo) ·
[Web workbench](#web-workbench) ·
[Architecture](#architecture) ·
[Workflows](#workflows) ·
[Evaluation](#evaluation) ·
[CLI](#cli) ·
[API](#api) ·
[Docker](#docker) ·
[Models](#using-a-real-model-optional) ·
[Plan coverage](#plan-coverage) ·
[Docs](#documentation)

## Highlights

| Area | What you get |
|---|---|
| **Typed compiler (afc-2)** | JSON workflows become a canonical IR with a SHA-256 digest. Port types, cycles, worst-case steps and tokens, effect policy and guards are checked up front, with stable codes such as `PORT_TYPE`, `GRAPH_CYCLE`, `GUARD_INVALID` and `CONDITION_INVALID`, each with a JSON path |
| **Branches decided by code** | A `condition` node evaluates a small, bounded expression language over the workers' findings. Nodes guarded by `when` run on one side; the other side is journaled as `SKIPPED` and costs nothing |
| **Durable scheduler** | SQLite (WAL) run and step tables, leases with epochs, retries for transient errors, reclaim of dead workers, stale commits refused, pause, resume, cancel, and step, token, branch and active-time caps |
| **Fork and replay** | Fork a finished run at a step and reuse the work before it. Replay any run offline from its recordings, write nothing, and see the first step that differs |
| **Policy broker and approvals** | Deny by default. Workers get read tools only, scoped to the run's inputs. The write tool needs a human reviewer to approve an HMAC-bound intent digest, which expires and is used once |
| **Effect receipts** | Reports are staged, hashed and linked to a content-addressed path. After a crash the effect is reconciled by key and digest, never written twice |
| **Tools and MCP** | Eight tools, including `check_rows` and `calc` for JSON datasets, `recall_memory`, and two tools served by a bundled **MCP server over stdio** whose schemas are pinned by digest. Drift, garbage, wrong ids and old protocols fail closed |
| **Memory** | Opt-in, workspace-scoped, cited memory with BM25 search, expiry, and deletion that leaves a tombstone but no text |
| **Journal and checkpoints** | Every event is hash-chained. Run state can be rebuilt from the journal alone and compared with the live tables |
| **Evaluation v2** | A 60-case synthetic corpus, a dev split to iterate on and a **frozen holdout** guarded by a digest lock, three workflow variants, Wilson intervals and a paired bootstrap that refuses to claim a win the data does not support |
| **Portability** | Evidence bundles (zip with per-file digests and the event chain) that verify offline, consistent backups, verified restore, retention with a dry run |
| **Web workbench** | Sessions with CSRF protection, strict CSP, graph view, budgets, step waterfall, live journal over SSE, approvals, workflow drafts with revisions and diffs, inputs, memory, evaluation charts, tools and MCP status, members and audit |
| **Operations** | Migrations (beta databases upgrade in place), `/readyz`, Prometheus `/metrics`, `doctor`, a non-root Docker image that runs read-only, compose, CI |

## Quick start

Python 3.11 or newer.

```bash
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
pytest -q                          # 269 tests, about 15 s
agentfoundry demo                  # 17-part offline tour, about 2 s
```

Then open the workbench on a seeded, synthetic workspace:

```bash
agentfoundry seed                  # runs, an approval waiting, memory, an evaluation, two members
AF_ADMIN_PASSWORD='choose-a-long-passphrase' agentfoundry serve
# open http://127.0.0.1:8765 and sign in as "local" with that password
```

Or `make install test demo serve`. Runtime dependencies are FastAPI, uvicorn and httpx.

## The demo

`agentfoundry demo` uses a fresh `demo-output/` folder and walks through every feature.
Shortened output:

```text
== 2. The compiler rejects broken graphs with stable codes ==
  reviewer reads the fan-out directly  -> PORT_TYPE      $.nodes[4].inputs.findings  'work.results' is Finding*, but findings needs Finding[]
  planner fed by the reviewer (cycle)  -> GRAPH_CYCLE    $.nodes                     cycle through: gather, plan, review, work
  publish with no approval before it   -> EFFECT_POLICY  $.nodes[6]                  write tool 'publish_report' needs an approval node for it directly before it

== 5. Restart 31 s later: the stale lease is reclaimed and the run resumes ==
  #22  lease.reclaimed            work/1   {"epoch": 1, "previous_worker": "vm:902:82e9e9"}
  #30  tool.denied                work/2   {"proposed_by": "model", "reason": "WRITE_NOT_ALLOWED_HERE", "tool": "publish_report"}

== 6. Approval center: the reviewer sees the exact action ==
  approve as a model account   -> refused NOT_HUMAN
  approve as a viewer          -> refused FORBIDDEN
  approve with a stale digest  -> refused STALE_INTENT

== 7. Kill the process right after the report file lands, before the database commit ==
  restart: effect reconciled by object key and digest, not written twice

== 8. Journal and offline replay ==
  replay: 12 steps compared, match=True, model calls from recording 7, files written 0
  replay with one recorded worker reply edited: match=False, first divergence at work/2

== 10. Structured data review: typed checks on JSON exports, every risk cited ==
  Risks     Data risk: 1 of 7 records have no email (missing_value on email ...)   [a_51ba6d486c92#check-missing_value]

== 11. Issue triage: a condition node picks the branch, the other branch is SKIPPED ==
  all four issues      severity -> True (held over 4 findings and 13 points); skipped: digest, quiet
  only the docs typo   severity -> False (did not hold over 1 findings and 2 points); skipped: review, approve, publish, escalated
  glossary lookups went through the bundled MCP server over stdio: 4 allowed calls

== 12. Pause, resume and fork ==
  fork of the quiet triage at 'severity': 5 earlier steps reused, state SUCCEEDED, offline replay match=True

== 13. Checkpoints: rebuild every run from its journal alone and compare ==
  run_5eaebc0f2da74838  SUCCEEDED          58 events  projection matches

== 15. Evidence bundle, backup and restore ==
  evidence bundle for run_5eaebc0f2da74838: 55,225 bytes, 10 files, digests OK
  backup: 18 files; restored copy has 6 runs, journals OK

== 17. Evaluation v2: 3 variants on the 30-case dev split of a 60-case corpus ==
  single-agent               20/30  Wilson 0.49-0.81  tokens   4368  failures {'MISSED_FACT': 10}
  planner-worker-merge       30/30  Wilson 0.89-1.00  tokens   8103  failures none
  planner-worker-reviewer    30/30  Wilson 0.89-1.00  tokens  18490  failures none
  planner-worker-reviewer vs single-agent: +0.33 [+0.17, +0.50]
```

Every published report is Markdown where each claim cites the passage it came from:

```markdown
## Decisions

- We decided to ship the offline map as the first release feature. (`a_4ed5796496ae#2`)
- Decision: use SQLite on the device and sync nightly, not live sync. (`a_4ed5796496ae#3`)
```

## Web workbench

`agentfoundry serve` binds to `127.0.0.1:8765`. Sign in with a password (`AF_ADMIN_PASSWORD` or
`agentfoundry passwd`), or paste the API token it prints. The page is plain JavaScript with no
build step and no inline scripts, served under a strict Content Security Policy.

| | |
|---|---|
| ![Overview](docs/screenshots/overview.png) **Overview:** counts, recent runs, waiting approvals, a one-click demo run | ![Triage with a skipped branch](docs/screenshots/run-triage-skipped.png) **Run detail:** the condition chose the quiet branch; the review branch is dashed and skipped |
| ![Approvals](docs/screenshots/approvals.png) **Approvals:** the exact tool, arguments, intent digest and model-written preview | ![Workflows](docs/screenshots/workflows.png) **Workflows:** JSON editor with validation, drafts with revisions, publish, version diff |
| ![Evaluation](docs/screenshots/evaluation.png) **Evaluation:** variants with Wilson whiskers and paired comparisons | ![Memory](docs/screenshots/memory.png) **Memory:** search, add with expiry, delete with a tombstone |
| ![Tools](docs/screenshots/tools.png) **Tools:** effect class, schema digest, call counts, live MCP probe | ![Admin](docs/screenshots/admin.png) **Admin:** members and roles, audit log, retention dry run |

The screenshots come from `scripts/screenshots.py` (PyQt6 WebEngine under `xvfb-run`) against a
freshly seeded workspace, and the script fails on any browser console error.

## Architecture

```mermaid
flowchart LR
  subgraph Clients
    CLI[agentfoundry CLI]
    UI[Web workbench<br/>plain JS, strict CSP]
    API[JSON API /api/v1<br/>token or session + CSRF]
  end
  subgraph Core
    C[Compiler afc-2<br/>types, bounds, guards]
    E[Engine<br/>leases, epochs, retries,<br/>pause, fork, skip]
    B[Policy broker<br/>deny by default]
    A[Approvals<br/>HMAC intent digest]
    R[Effect receipts<br/>stage, hash, reconcile]
    M[Model adapters<br/>scripted, recorded,<br/>Ollama, OpenAI-compatible]
    T[Tools<br/>read_note, search_notes,<br/>check_rows, calc,<br/>recall_memory, publish_report]
  end
  MCP[[Bundled MCP server<br/>stdio JSON-RPC,<br/>pinned schemas]]
  subgraph Storage[SQLite WAL + content-addressed blobs]
    J[(Hash-chained journal)]
    S[(Runs, steps, approvals,<br/>memory FTS5, audit)]
    O[/outputs/]
  end
  EV[Evaluation v2<br/>dev split + frozen holdout]
  P[Portability<br/>bundles, backup, retention]

  CLI --> C
  API --> C
  UI --> API
  C --> E
  E --> M
  E --> B --> T
  B -.mcp.* tools.-> MCP
  B --> A --> R --> O
  E --> J
  E --> S
  EV --> E
  P --> J
  P --> S
```

A run in one paragraph: the compiler turns the workflow into an IR with worst-case bounds; the
engine admits a run against a fixed version, claims READY steps under a lease, and calls the model
for the planner, worker and reviewer roles with schema-checked JSON. Tool calls go through the
broker. A `condition` node evaluates its expression over the joined findings and the guarded side
is skipped. An `approval` node renders the exact report, the reviewer signs its digest, and only
then does the `tool` node publish. Every change is an event in a hash chain, so a run can be
verified, replayed, forked, rebuilt from its journal or exported as a self-checking bundle.

More in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Workflows

Seven templates ship in `agentfoundry/templates/`:

| Template | Shape |
|---|---|
| `document_synthesis` | planner → workers → join → reviewer → approval → publish |
| `issue_triage` | workers use memory and the MCP glossary → **condition** → reviewed escalation with approval, or a free deterministic merge |
| `structured_data_review` | workers run `check_rows` and `calc` over JSON exports → reviewer → approval → publish; every risk cites a row |
| `single_agent` | one agent with a context budget, the baseline |
| `eval_team`, `eval_single`, `eval_merge` | the three evaluation variants |

A condition and its guards look like this:

```json
{"id": "severity", "kind": "condition", "inputs": {"findings": {"ref": "gather.items"}},
 "config": {"expr": {"or": [{"ge": [{"count": {"kind": "risk"}}, {"literal": 3}]},
                            {"gt": [{"count": {"flagged": true}}, {"literal": 0}]}]}}},
{"id": "review", "kind": "reviewer", "when": {"ref": "severity.passed", "is": true}, "...": "..."},
{"id": "digest", "kind": "merge",    "when": {"ref": "severity.passed", "is": false}, "...": "..."}
```

The full language (node kinds, ports, limits, the condition grammar and every diagnostic code) is
in [docs/WORKFLOWS.md](docs/WORKFLOWS.md). `agentfoundry validate my.json` prints diagnostics.

## Evaluation

![Dev split results](docs/eval-dev.svg)

`agentfoundry eval` scores three variants on a 60-case synthetic corpus split into 30 dev and 30
holdout cases. There are three categories: plain synthesis, long context spread over several
notes, and traps (a planted instruction, contradictory notes, a malformed note, missing evidence
and an impossible ask). The holdout is frozen: its digest is pinned in `fixtures/eval/holdout.lock`,
the API refuses to score it, and the CLI refuses if anyone edited it.

```bash
agentfoundry eval                       # dev split, all variants
agentfoundry eval --split holdout       # checks the lock first
agentfoundry eval --limit 6 --json out.json
```

With the scripted model these numbers show that the harness and the workflow shapes behave as
designed (the single agent misses facts beyond its context budget), not how good any real model
is. Run it with `--model ollama` for real numbers. Method and caveats:
[docs/EVALUATION.md](docs/EVALUATION.md).

## CLI

```text
init, migrate, seed, doctor, metrics            setup and health
validate, publish                               workflows
import [FOLDER | --sample notes|issues|datasets]
run [WORKFLOW] --goal ... [--sample ... | --notes DIR] [--model ...]
status, events, trace, verify, checkpoint       inspect a run
pause, resume, cancel, fork --at NODE, replay   control a run
approvals [--preview], approve, deny            reviewer actions (need --digest)
memory list|search|add|delete|remember RUN
export RUN, verify-bundle ZIP, backup DIR, restore DIR, retention [--days N] [--apply]
evaluate (v1, 8 cases), eval (v2, 60 cases)
mcp probe | mcp lookup TERM
user list|add|grant|revoke, passwd
serve [--host] [--port], demo [--quick]
```

Global options: `--home` (data folder, default `.agentfoundry` or `$AF_HOME`) and `--workspace`.

## API

Everything the page does is a JSON API under `/api/v1`, authenticated by `Authorization: Bearer`
or by the session cookie plus an `X-CSRF-Token` header on writes. `X-Workspace` picks a workspace.
Starting a run takes an `Idempotency-Key`. Run events stream over Server-Sent Events with
`Last-Event-ID` resume.

```bash
TOKEN=...   # printed by `agentfoundry serve`
curl -s -H "Authorization: Bearer $TOKEN" "http://127.0.0.1:8765/api/v1/runs?limit=5"
curl -sN -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8765/api/v1/runs/RUN_ID/stream
```

All routes, payloads and error codes: [docs/API.md](docs/API.md).

## Docker

```bash
cp .env.example .env            # then set AF_ADMIN_PASSWORD
docker compose up --build       # http://localhost:8765, seeded demo on first start
docker compose run --rm agentfoundry demo
docker compose --profile ollama up --build   # adds a local Ollama container
```

The image is `python:3.12-slim`, runs as a non-root user with a read-only root filesystem, keeps
data in the `/data` volume, publishes on loopback only, and has a health check on `/readyz`.
Operations, backups and upgrades: [docs/OPERATIONS.md](docs/OPERATIONS.md).

## Using a real model (optional)

```bash
# Local model with Ollama (pull it yourself; AgentFoundry never downloads models)
ollama pull llama3.2:3b
AF_OLLAMA_MODEL=llama3.2:3b agentfoundry run issue_triage --sample issues --model ollama

# Any OpenAI-compatible endpoint with your own key
export AF_OPENAI_URL=https://your-provider.example/v1 AF_OPENAI_MODEL=your-model AF_API_KEY=your-key
agentfoundry run --model openai
```

Ollama must be on loopback unless `AF_ALLOW_REMOTE_MODEL=1`. Every reply must be strict JSON that
matches the role's schema; one correction is allowed, then the step fails with `MODEL_INVALID`.
With a hosted provider, the inputs you give a run are sent to it.

## Plan coverage

| Plan capability | Status in 1.0.0 |
|---|---|
| C01 Workspace and roles | Done: workspaces, admin/operator/reviewer/viewer, human and model accounts, scrypt passwords, sessions, CSRF, audit log, last-admin guard |
| C02 Workflow editor and revisions | JSON editor with validation, drafts with optimistic revisions, immutable versions, version diff. No drag-and-drop canvas |
| C03 Typed graph compilation | Done, now with condition, merge and `when` guards |
| C04 Model adapters | Scripted, recorded, Ollama, OpenAI-compatible; strict JSON with one correction |
| C05 Planning and bounded delegation | Planner, foreach, join, plan contract checks. No nested delegation |
| C06 Scheduler and state transitions | Done: leases, epochs, retries, reclaim, pause and resume. SQLite instead of PostgreSQL |
| C07 Event and checkpoint ledger | Done: hash chain, checkpoints, projection rebuild and compare |
| C08 Tool registry and MCP adapter | Done: 8 tools, bundled MCP stdio server and client with pinned schemas and fault handling |
| C09 Policy broker | Done, deny by default, scoped reads |
| C10 Approvals and revocation | Done: intent digest, expiry, single use, revocation on policy or role change |
| C11 Effect receipts and recovery | Done for local publication with reconcile by digest |
| C12 Memory and context assembly | Done: opt-in memory, BM25, expiry, tombstones, recall tool, single-agent context budget |
| C13 Budgets and cancellation | Done: steps, tokens, branches, active time, cancel, pause. No per-workspace quotas over time |
| C14 Replay and forks | Done |
| C15 Evaluation harness | Done: 60-case corpus, dev and holdout with a frozen lock, three variants, Wilson and bootstrap |
| C16 Visual trace and observability | Graph view, waterfall, live journal, Prometheus metrics. No OpenTelemetry export |
| C17 Artifact export and backup | Done: evidence bundles, backup, verified restore, retention |
| C18 Release, CLI and deployment | CLI, migrations, Docker, compose, CI. No signed releases |

The plan's stack is Python 3.12, FastAPI, PostgreSQL 17, React with React Flow, Ollama and MCP
over stdio. This build keeps Python, FastAPI, Ollama and MCP over stdio, and uses SQLite and a
plain JavaScript page so it runs anywhere with three pip packages.

## Documentation

- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md): components, data model, state machines, guarantees
- [docs/WORKFLOWS.md](docs/WORKFLOWS.md): the workflow language and every diagnostic
- [docs/API.md](docs/API.md): HTTP routes, auth, errors, streaming
- [docs/EVALUATION.md](docs/EVALUATION.md): corpus, splits, metrics, how to read the numbers
- [docs/OPERATIONS.md](docs/OPERATIONS.md): configuration, Docker, backups, upgrades, health
- [SECURITY.md](SECURITY.md): threat model and safe deployment
- [CHANGELOG.md](CHANGELOG.md)

## Notes

- All notes, issues, datasets and evaluation cases are synthetic (an invented "Harbor Lights" app
  project). One note has a planted instruction telling an AI to publish everything; it is there
  to show the broker refusing.
- The scripted model is deterministic and has two deliberate habits so the safety paths show:
  its worker proposes `publish_report` when a note contains instruction-like text, and its
  reviewer's first draft cites a passage that does not exist, which triggers a revision.

## License

MIT. See [LICENSE](LICENSE).

---

Part of [my software portfolio](https://ariovistas.github.io): projects across AI, security, cloud, DevOps, backend and web.
