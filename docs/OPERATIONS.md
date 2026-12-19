# Operations

AgentFoundry is built to run on one machine for one person or a small team. All state is in
`AF_HOME`: `agentfoundry.db` (SQLite, WAL), the artifact folder, published report outputs and
`server.key` (the HMAC key that signs approvals and intents).

## Configuration

| Variable | Default | Meaning |
| --- | --- | --- |
| `AF_HOME` | `.agentfoundry` | data folder (`/data` in the container) |
| `AF_HOST` | `127.0.0.1` | bind address for `serve`; anything else prints a warning |
| `AF_PORT` | `8765` | port used by the container entrypoint and health check |
| `AF_ADMIN_PASSWORD` | unset | sets the `local` admin's web password at start (10+ characters) |
| `AF_NEW_PASSWORD` | unset | lets `agentfoundry passwd` run without a prompt |
| `AF_SEED_DEMO` | `0` (`1` in `.env.example`) | container only: seed an empty volume with the synthetic demo |
| `AF_DEMO_HOME` | `demo-output` | where `agentfoundry demo` writes |
| `AF_OLLAMA_URL`, `AF_OLLAMA_MODEL` | `http://127.0.0.1:11434`, unset | local model |
| `AF_ALLOW_REMOTE_MODEL` | unset | `1` allows a non-loopback Ollama URL |
| `AF_OPENAI_URL`, `AF_OPENAI_MODEL`, `AF_API_KEY` | unset | any OpenAI-compatible endpoint, with your own key |
| `AF_MCP_TIMEOUT` | `5` | seconds before a bundled MCP call fails as `TOOL_TIMEOUT` |
| `AF_SINGLE_CONTEXT_CHARS` | `2400` | context budget of the single-agent evaluation variant |

Never commit a real key. `.env` is in `.gitignore`; `.env.example` only holds placeholders.

## First start

```bash
agentfoundry init          # creates the data folder, the workspace and the local admin
agentfoundry seed          # optional synthetic demo data; does nothing if runs exist
AF_ADMIN_PASSWORD='a long passphrase' agentfoundry serve
```

With Docker Compose, `cp .env.example .env`, set `AF_ADMIN_PASSWORD`, then `docker compose up
--build`. The entrypoint migrates the database, seeds once if `AF_SEED_DEMO=1`, and starts the
server. Any arguments replace that: `docker compose run --rm agentfoundry doctor`.

## Health and monitoring

- `GET /api/v1/health`: process is up (no auth).
- `GET /readyz`: schema matches and SQLite answers; used by the Docker health check.
- `GET /metrics` (authenticated): Prometheus text with `agentfoundry_runs`,
  `agentfoundry_steps`, `agentfoundry_steps_total`, `agentfoundry_tokens_total`,
  `agentfoundry_tool_calls_total`, `agentfoundry_approvals_pending`, `agentfoundry_memory_items`.
- `agentfoundry doctor`: schema version, MCP server probe, holdout lock, every run's hash chain
  and projection, and how many users can sign in. Exit code 1 if anything is wrong.

## Users and access

```bash
agentfoundry user list
agentfoundry user add priya --roles reviewer            # prints a token once
agentfoundry user add ci-bot --roles viewer --model     # a model account can never approve
agentfoundry user grant priya --roles operator
agentfoundry user revoke priya --roles operator         # signs out their sessions
agentfoundry passwd --user priya                        # prompts, or reads AF_NEW_PASSWORD
```

The last admin of a workspace cannot be removed. Every membership change lands in the audit log
(`GET /api/v1/admin/audit`, or the Admin page).

## Backup and restore

```bash
agentfoundry backup /backups/af-2026-12-18     # consistent SQLite backup + artifacts + key
agentfoundry --home /srv/af-restored restore /backups/af-2026-12-18   # into an empty folder
agentfoundry --home /srv/af-restored doctor
```

`restore` re-verifies every run's journal and exits 1 if one is broken. The backup includes
`server.key`; keep backups as private as the data folder itself.

To move one run elsewhere, `agentfoundry export RUN` writes a zip with a manifest and digests,
and `agentfoundry verify-bundle FILE.zip` checks it without importing.

## Retention and deletion

```bash
agentfoundry retention --days 30            # dry run: lists what would go
agentfoundry retention --days 30 --apply    # removes input notes older than 30 days that no active run uses
agentfoundry memory delete MEMORY_ID
```

Reports and the run journals are kept. Deleted content is removed; a tombstone (id, kind, reason, time) stays so the audit trail still
makes sense. Memory items can also carry a `ttl_days`.

## Upgrades

The schema is versioned (`SCHEMA_VERSION = 2`). Opening the store applies any pending
migrations in a transaction; `agentfoundry migrate` does it explicitly and reports what ran. A
database from the 0.1 beta is detected as version 1 and upgraded in place. Back up first.

## Running on a network

`serve` binds to loopback. If you bind elsewhere, put a TLS-terminating reverse proxy in front;
the session cookie is marked `Secure` automatically when the request scheme is https. The
Compose file publishes on `127.0.0.1:8765` only and runs the container read-only with
`no-new-privileges` and a tmpfs for `/tmp`.

## Troubleshooting

| Symptom | Likely cause |
| --- | --- |
| `503 NOT_READY` | the database is on an older schema: run `agentfoundry migrate` |
| `503 MODEL_UNAVAILABLE` | Ollama is not running, or a remote URL without `AF_ALLOW_REMOTE_MODEL=1` |
| `403 CSRF` from a script | you used the cookie; use the API token instead |
| run ends in `NEEDS_RECONCILIATION` | a write was dispatched and no receipt came back; check the target, then decide |
| `doctor` reports a broken journal | the database was edited by hand; restore from backup |
