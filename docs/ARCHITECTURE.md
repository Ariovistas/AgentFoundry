# Architecture

AgentFoundry is a single Python package with no external services. Everything durable lives in
one SQLite database (WAL mode) plus a content-addressed artifact folder under `AF_HOME`
(default `.agentfoundry`). The web app, the CLI and the demo all call the same service layer.

```mermaid
flowchart LR
    subgraph Clients
        UI[Web UI<br/>static SPA]
        CLI[CLI]
        DEMO[demo / seed]
    end
    UI -->|cookie + CSRF| API[FastAPI app<br/>api.py]
    CLI --> SVC
    DEMO --> SVC
    API --> SVC[service.py]
    SVC --> COMP[compiler.py<br/>afc-2 validator]
    SVC --> ENG[engine.py<br/>scheduler + leases]
    ENG --> MOD[models.py<br/>scripted / ollama / openai-compatible]
    ENG --> TOOLS[tools.py<br/>registry + broker]
    TOOLS --> MCP[mcp/server.py<br/>pinned stdio server]
    TOOLS --> BROKER[broker.py<br/>approvals, HMAC intents]
    ENG --> STORE[(store.py<br/>SQLite WAL + artifacts)]
    SVC --> EVAL[evaluation.py]
    SVC --> PORT[portability.py<br/>export, backup, retention]
    EVAL --> ENG
    PORT --> STORE
```

## Modules

| Module | Role |
| --- | --- |
| `compiler.py` | Validates a workflow document (format `afc-2`) and returns either a frozen, digested plan or a list of diagnostics with JSON paths. Checks node kinds, port types, guards, effects, limits, cycles, reachability and condition grammar. |
| `engine.py` | Runs a published version. Steps move `READY → LEASED → RUNNING → SUCCEEDED`, or end as `SKIPPED`, `FAILED_FINAL`, `CANCELLED`, `WAITING_APPROVAL` or `UNKNOWN_EFFECT`. Each claim takes a lease with an epoch, so a stale worker cannot commit after its lease was reclaimed. Supports pause, resume, cancel, fork at a node, replay and wall-time limits. |
| `models.py` | Model adapters. The default `scripted` model is deterministic and offline. `ollama` and `openai` speak to local or remote endpoints; remote ones need `AF_ALLOW_REMOTE_MODEL=1`. Every model output is parsed against a JSON schema (`schemas.py`) before the engine trusts it. |
| `tools.py` | The tool registry. Each tool declares inputs, outputs and an effect (`PURE_READ` or `OWNED_WRITE`). Writes go through the broker, never straight to the store. |
| `broker.py` | Turns a proposed write into an *action* with an intent digest, records an approval request, checks a reviewer's decision (role, human, not stale, signed), then dispatches exactly once and records a receipt. |
| `mcp/server.py` / `mcp/client.py` | A small bundled MCP server over stdio and a client that pins each tool's schema digest. Drift, bad JSON, wrong ids and slow answers fail closed. |
| `store.py` | Schema, migrations (`SCHEMA_VERSION = 2`), users, sessions, roles, hash-chained event journal, artifacts, memory (FTS5), audit log, drafts and tombstones. |
| `evaluation.py` | The 60-case harness, scoring, failure taxonomy, Wilson intervals and paired bootstrap. |
| `portability.py` | Run export bundles with a manifest and digests, verification, backup, restore and retention. |
| `checkpoint.py`, `report.py`, `canonical.py` | Run projections, Markdown report rendering and canonical JSON for digests. |
| `api.py` | HTTP API, SSE stream, static files, security headers. |
| `cli.py` | Every command, including `demo`, `seed`, `doctor` and `serve`. |

## Data model

The main tables are `workspace`, `user`, `membership`, `workflow`, `workflow_version`, `run`,
`step`, `model_call`, `tool_call`, `action`, `approval`, `receipt`, `event`, `artifact`,
`memory_item` (+ `memory_fts`), `checkpoint`, `evaluation`, `session`, `audit`, `draft`,
`tombstone` and `idempotency`.

- **Event journal.** Every state change appends an event whose hash covers the previous event's
  hash. `agentfoundry verify RUN` recomputes the chain and checks the run's final state against a
  projection built only from events.
- **Artifacts.** Notes and reports are stored by SHA-256. A run's inputs are artifact ids, so a
  replay sees exactly the bytes the original run saw.
- **Checkpoints.** The engine writes a projection of the run after each step. `checkpoint` and
  `fork` use them to restart from a node without re-running earlier steps.
- **Tombstones.** Deleting memory or running retention leaves a tombstone row (id, kind, reason,
  time) and removes the content.

## Run lifecycle

```mermaid
stateDiagram-v2
    [*] --> RUNNING
    RUNNING --> PAUSED: pause
    PAUSED --> RUNNING: resume
    RUNNING --> WAITING_APPROVAL: approval node or owned write
    WAITING_APPROVAL --> RUNNING: approved
    WAITING_APPROVAL --> FAILED: denied
    RUNNING --> SUCCEEDED
    RUNNING --> FAILED: budget, policy, model or tool error
    RUNNING --> CANCELLED: cancel
    SUCCEEDED --> [*]
    FAILED --> [*]
    CANCELLED --> [*]
```

If a write was dispatched but no receipt came back, the run ends in `NEEDS_RECONCILIATION`
instead of guessing, and the action is recorded as `effect.unknown`.

A fork copies the succeeded steps before the chosen node into a new run and starts from there.
A replay re-runs a finished run offline from its recorded model and tool outputs, writes
nothing, and reports the first step whose output differs.

## Why these choices

- **SQLite, one file.** The plan asks for a local-first tool that a reviewer can run in one
  command. WAL mode lets the API read while a run writes.
- **Deterministic default model.** Tests, the demo, the screenshots and CI all use the scripted
  model, so every number in the README can be reproduced offline.
- **Approvals bound to an intent digest.** A reviewer approves the exact bytes of an action. If the
  action changes after they looked, the decision is refused with `STALE_INTENT`.
