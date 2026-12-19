# HTTP API

All routes live under `/api/v1` and speak JSON. Start the server with `agentfoundry serve`
(loopback, port 8765 by default).

## Signing in

There are two ways in:

- **Token.** `agentfoundry serve` prints an API token for the local admin on each start (a new
  one each time; only its hash is stored). Send it as `Authorization: Bearer <token>`.
- **Browser session.** `POST /api/v1/login` with `{"name": "local", "password": "..."}` sets an
  HttpOnly, SameSite=Strict `af_session` cookie (8 hours) and returns `{"csrf": "...",
  "workspaces": [...]}`. Every unsafe request that uses the cookie must also send that value as
  `X-CSRF-Token`, or it fails with `403 CSRF`. Set the password with `AF_ADMIN_PASSWORD` or
  `agentfoundry passwd`.

`X-Workspace` picks the workspace; the caller must be a member. Objects in other workspaces
answer `404`, so their existence is not revealed.

### Roles

| Role | Can |
| --- | --- |
| `viewer` | read workflows, runs, events, reports, memory and tools |
| `operator` | publish versions, start, pause, resume, cancel, fork and replay runs, import notes, write memory, run evaluations |
| `reviewer` | decide approvals (and only a human user can) |
| `admin` | manage members and roles, read the audit log, apply retention |

## Routes

| Method | Path | Notes |
| --- | --- | --- |
| GET | `/api/v1/health` | liveness, no auth |
| GET | `/readyz` | readiness: schema version matches and the database answers; `503 NOT_READY` otherwise |
| GET | `/metrics` | Prometheus text format |
| POST | `/api/v1/login`, `/api/v1/logout` | browser session |
| GET | `/api/v1/session`, `/api/v1/me` | current user, roles, workspaces |
| GET | `/api/v1/workflows` | workflows with their versions and node graphs |
| GET | `/api/v1/templates` | built-in templates by name |
| POST | `/api/v1/validate` | compile a document, return diagnostics |
| POST | `/api/v1/versions` | publish a version (operator) |
| GET | `/api/v1/versions/{a}/diff/{b}` | added, removed and changed nodes, limit changes |
| GET/PUT | `/api/v1/drafts`, `/api/v1/drafts/{name}` | editor drafts; PUT needs the current `revision` |
| GET/POST | `/api/v1/notes` | list or upload notes (max size enforced, `413 TOO_LARGE`) |
| POST | `/api/v1/notes/sample?set=notes` | import a bundled sample set: `notes`, `issues` or `datasets` |
| GET | `/api/v1/artifacts/{id}` | artifact bytes |
| POST | `/api/v1/versions/{vid}/runs` | `{"goal", "notes": [artifact ids], "model"}`; send `Idempotency-Key` to make retries safe |
| GET | `/api/v1/runs`, `/api/v1/runs/{id}` | list (filters, `limit`) and detail with steps |
| GET | `/api/v1/runs/{id}/events` | journal events after `after` |
| GET | `/api/v1/runs/{id}/stream` | Server-Sent Events, see below |
| POST | `/api/v1/runs/{id}/cancel`, `/pause`, `/resume` | run control (operator) |
| POST | `/api/v1/runs/{id}/fork` | `{"at": "node_id"}`; copies earlier steps into a new run |
| POST | `/api/v1/runs/{id}/replay` | offline replay from recordings; writes nothing, reports the first divergence |
| GET | `/api/v1/runs/{id}/verify` | hash chain and projection check |
| GET | `/api/v1/runs/{id}/trace` | timeline of steps, model calls and tool calls |
| GET | `/api/v1/runs/{id}/export` | zip bundle with manifest and digests |
| POST | `/api/v1/runs/{id}/remember` | save a succeeded run's claims to memory |
| GET | `/api/v1/runs/{id}/report` | the report as Markdown |
| GET | `/api/v1/approvals` | pending and decided approvals with the intent preview |
| POST | `/api/v1/approvals/{id}/decision` | `{"decision": "approve"|"deny", "intent_digest": "...", "reason": "..."}` |
| GET/POST | `/api/v1/memory` | list, search (`q`), or add (`ttl_days` 1 to 3650) |
| DELETE | `/api/v1/memory/{id}` | delete and leave a tombstone |
| GET | `/api/v1/tools`, `/api/v1/tools/mcp` | tool registry; live MCP probe with pinned digests |
| GET/POST | `/api/v1/evaluations` | list or run a dev-split evaluation; the holdout is CLI only |
| GET/POST | `/api/v1/admin/members` | members and roles (admin) |
| DELETE | `/api/v1/admin/members/{uid}/roles/{role}` | revoke a role; the last admin cannot be removed |
| GET | `/api/v1/admin/audit` | audit log |
| POST | `/api/v1/admin/retention` | `{"older_than_days": N, "dry_run": false}`; a dry run is the default |
| GET | `/api/v1/admin/tombstones` | what was deleted, when and why |

## Streaming

`GET /api/v1/runs/{id}/stream` sends `journal` events (the event row as JSON, with the sequence
number as the SSE id) and a final `end` event when the run reaches a terminal or waiting state.
Reconnect with `Last-Event-ID` (or `?after=N`) to get exactly the events you missed.
`max_seconds` (0.5 to 60, default 25) bounds one connection.

```bash
curl -sN -H "Authorization: Bearer $TOKEN" "http://127.0.0.1:8765/api/v1/runs/$RUN/stream?after=0"
```

## Example: start a run and approve it

```bash
H="Authorization: Bearer $TOKEN"; B=http://127.0.0.1:8765/api/v1
VID=$(curl -s -H "$H" $B/workflows | python3 -c \
  "import sys,json; print([w for w in json.load(sys.stdin) if w['name']=='document-synthesis'][0]['version'])")
NOTES=$(curl -s -X POST -H "$H" "$B/notes/sample?set=notes" | python3 -c "import sys,json; print(json.dumps(json.load(sys.stdin)['ids']))")
curl -s -H "$H" -H "Idempotency-Key: demo-1" -H "Content-Type: application/json" \
  -d "{\"goal\": \"Summarise the launch notes\", \"notes\": $NOTES}" $B/versions/$VID/runs
curl -s -H "$H" $B/approvals          # shows the intent preview and its digest
curl -s -H "$H" -H "Content-Type: application/json" \
  -d '{"decision": "approve", "intent_digest": "<digest from the approval>"}' \
  $B/approvals/<approval id>/decision
```

`/workflows` lists versions newest first, so the first match is the latest version. The
decision needs a user with the `reviewer` role; the local admin has it.

## Errors

Errors look like `{"code": "...", "message": "...", "details": [...], "request_id": "req_..."}`.
Compiler errors put each diagnostic in `details`.

| Status | Codes |
| --- | --- |
| 400 | `BAD_INPUT`, `BAD_DECISION` |
| 401 | `UNAUTHENTICATED`, `BAD_LOGIN` |
| 403 | `FORBIDDEN`, `CSRF`, `NOT_HUMAN`, `HOLDOUT_CLI_ONLY` |
| 404 | `NOT_FOUND` |
| 409 | `BAD_STATE`, `REVISION_CONFLICT`, `IDEMPOTENCY_MISMATCH`, `NOT_FORKABLE`, `NOT_REPLAYABLE`, `NOT_REMEMBERABLE`, `LAST_ADMIN`, `STALE_INTENT`, `ALREADY_DECIDED`, `RUN_NOT_WAITING` |
| 413 | `TOO_LARGE` |
| 429 | `QUOTA` |
| 503 | `MODEL_UNAVAILABLE`, `NOT_READY` |

## Security headers

Every response carries a strict `Content-Security-Policy` (no inline script, no third-party
origins), `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY` and
`Referrer-Policy: no-referrer`.
