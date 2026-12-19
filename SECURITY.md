# Security

AgentFoundry is a **local-first portfolio project**. It is designed to be safe on one machine and
behind a reverse proxy for a small team, and it has not had an external security review. Read
this before running it anywhere but your own laptop.

## Reporting a problem

Please open a GitHub issue that describes the problem without including private data or a
working exploit, or use GitHub's private vulnerability reporting if it is enabled on the repo.
I aim to reply within a week.

## Supported versions

| Version | Supported |
| --- | --- |
| 1.0.x | yes |
| 0.1.0b0 | no (upgrade; the database migrates in place) |

## Threat model

**Assets:** the notes you give runs, the reports runs produce, memory, the approval signing key,
user passwords and tokens, and the integrity of the audit trail.

**Trust boundaries:** the browser and API clients, the model (local or hosted), tool inputs
(note text is attacker-controllable), the bundled MCP server process, and the data folder on disk.

### What is in place

- **Loopback by default.** `serve` binds to `127.0.0.1` and warns if you choose another address.
  Compose publishes on `127.0.0.1:8765` only.
- **Authentication.** Passwords are hashed with scrypt; a failed login spends the same time as a
  successful one. API tokens and session tokens are random, shown once, and stored as SHA-256
  hashes. Browser sessions use an HttpOnly, SameSite=Strict cookie (Secure over https) that
  expires after 8 hours, and changing a password or removing a role signs the user out.
- **CSRF.** Every unsafe request made with the cookie must carry the session's `X-CSRF-Token`.
- **Browser hardening.** A strict Content-Security-Policy (`script-src 'self'`, no inline script,
  no third-party origins, `frame-ancestors 'none'`), `nosniff`, `X-Frame-Options: DENY`,
  `Referrer-Policy: no-referrer`. The UI escapes every piece of untrusted text before it reaches the page.
- **Authorization.** Roles (`viewer`, `operator`, `reviewer`, `admin`) are checked server-side
  on every route. Objects from another workspace answer 404. The last admin cannot be removed.
- **Model output is untrusted.** Every reply is parsed as strict JSON and validated against a
  schema before it can affect anything. Note text is sent to the model as quoted data, and workers
  are told to flag instruction-like passages instead of following them; workflows can route on
  those flags (see `issue_triage`).
- **Least privilege for agents.** Workers only get read tools, and reads are limited to the run's
  own inputs. The only write tool (`publish_report`) must sit directly behind an approval node; the
  compiler rejects any workflow where it does not.
- **Approvals bound to intent.** A reviewer approves an action's exact canonical bytes, signed
  with HMAC-SHA256 using `server.key`. A changed action is refused (`STALE_INTENT`), a model
  account can never approve (`NOT_HUMAN`), and each action dispatches once with a receipt. An
  unconfirmed write ends the run in `NEEDS_RECONCILIATION` instead of retrying blindly.
- **MCP pinning.** The bundled MCP server's tool schemas are pinned by digest. Schema drift,
  malformed JSON, wrong ids, old protocol versions and timeouts all fail closed.
- **Tamper evidence.** Each run's events form a hash chain. `verify`, `doctor` and `restore`
  recompute it. Exports carry a manifest of digests.
- **Bounded work.** Steps, tokens, branches and wall time have hard caps; uploads have a size
  limit; the number of active runs per workspace is capped (`429 QUOTA`).
- **Deletion.** Memory delete and retention remove content and leave only a tombstone.
- **Secrets on disk.** `server.key` is created with mode 0600. `.env`, data folders and keys are
  in `.gitignore` and `.dockerignore`. The repo contains only placeholders and test values.
- **Container.** Non-root user (uid 10001), read-only root filesystem, `no-new-privileges`,
  tmpfs `/tmp`, data in a named volume, health check on `/readyz`.
- **No network by default.** The scripted model makes no calls. Ollama must be on loopback
  unless `AF_ALLOW_REMOTE_MODEL=1`. The OpenAI-compatible adapter is used only when you set its
  variables, and then the inputs of those runs are sent to that provider.

### Known limits

- No TLS of its own: put a TLS-terminating reverse proxy in front before exposing it.
- No login rate limiting or account lockout yet; keep it off the open internet.
- SQLite and the artifact folder are not encrypted at rest. Protect the data folder and backups,
  which contain `server.key`.
- The supported-claim check is lexical and the injection flagging is pattern-based. Neither is a
  complete defence against a determined prompt injection; the approval step is the real control.
- Single-node only. There is no multi-process lease coordination beyond SQLite.
