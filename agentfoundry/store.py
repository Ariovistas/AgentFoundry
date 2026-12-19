"""SQLite persistence: workspaces, immutable workflow versions, runs, steps, the hash-chained
event journal, model and tool recordings, actions, approvals, receipts and artifacts.

The plan names PostgreSQL 17. The beta uses SQLite in WAL mode with BEGIN IMMEDIATE
transactions standing in for row locks, which is enough for one machine.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from agentfoundry.canonical import canonical_bytes, digest, sha256_bytes

MAX_INPUT_ARTIFACT = 1024 * 1024
ROLES = ("admin", "operator", "reviewer", "viewer")

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS workspace(id TEXT PRIMARY KEY, name TEXT UNIQUE NOT NULL,
  max_active_runs INTEGER NOT NULL DEFAULT 20, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS user(id TEXT PRIMARY KEY, name TEXT UNIQUE NOT NULL,
  kind TEXT NOT NULL CHECK(kind IN ('human','model')), token_hash TEXT);
CREATE TABLE IF NOT EXISTS membership(workspace_id TEXT NOT NULL REFERENCES workspace(id),
  user_id TEXT NOT NULL REFERENCES user(id), role TEXT NOT NULL,
  PRIMARY KEY(workspace_id, user_id, role));
CREATE TABLE IF NOT EXISTS policy(workspace_id TEXT PRIMARY KEY REFERENCES workspace(id),
  revision INTEGER NOT NULL, body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS artifact(id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL REFERENCES workspace(id),
  sha256 TEXT NOT NULL, media_type TEXT NOT NULL, size INTEGER NOT NULL, title TEXT NOT NULL,
  classification TEXT NOT NULL, storage_key TEXT NOT NULL, created_at REAL NOT NULL,
  UNIQUE(workspace_id, sha256));
CREATE TABLE IF NOT EXISTS workflow(id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL REFERENCES workspace(id),
  name TEXT NOT NULL, UNIQUE(workspace_id, name));
CREATE TABLE IF NOT EXISTS workflow_version(id TEXT PRIMARY KEY, workflow_id TEXT NOT NULL REFERENCES workflow(id),
  parent_id TEXT, schema_version INTEGER NOT NULL, canonical_json TEXT NOT NULL, sha256 TEXT NOT NULL,
  ir_json TEXT NOT NULL, compiler TEXT NOT NULL, created_by TEXT NOT NULL, created_at REAL NOT NULL,
  UNIQUE(workflow_id, sha256));
CREATE TABLE IF NOT EXISTS run(id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL REFERENCES workspace(id),
  version_id TEXT NOT NULL REFERENCES workflow_version(id), policy_version INTEGER NOT NULL,
  model_profile TEXT NOT NULL, mode TEXT NOT NULL DEFAULT 'live', parent_run_id TEXT,
  state TEXT NOT NULL, seq INTEGER NOT NULL DEFAULT 0, head_hash TEXT NOT NULL DEFAULT '',
  inputs_json TEXT NOT NULL, limits_json TEXT NOT NULL,
  used_steps INTEGER NOT NULL DEFAULT 0, used_tokens INTEGER NOT NULL DEFAULT 0,
  cancel_requested INTEGER NOT NULL DEFAULT 0, error_code TEXT, error TEXT,
  created_by TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS step(id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES run(id),
  node_id TEXT NOT NULL, iter TEXT NOT NULL DEFAULT '', topo INTEGER NOT NULL, status TEXT NOT NULL,
  attempt INTEGER NOT NULL DEFAULT 0, lease_epoch INTEGER NOT NULL DEFAULT 0, lease_until REAL,
  worker TEXT, output_json TEXT, output_digest TEXT, error_code TEXT, error TEXT,
  UNIQUE(run_id, node_id, iter));
CREATE TABLE IF NOT EXISTS model_call(id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL,
  step_key TEXT NOT NULL, attempt INTEGER NOT NULL, call_index INTEGER NOT NULL, role TEXT NOT NULL,
  request_digest TEXT NOT NULL, model_id TEXT NOT NULL, model_digest TEXT NOT NULL, options_json TEXT NOT NULL,
  response_text TEXT NOT NULL, input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL,
  latency_ms INTEGER NOT NULL, verdict TEXT NOT NULL, UNIQUE(run_id, step_key, attempt, call_index));
CREATE TABLE IF NOT EXISTS tool_call(id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL,
  step_key TEXT NOT NULL, attempt INTEGER NOT NULL, call_index INTEGER NOT NULL, tool_id TEXT NOT NULL,
  args_digest TEXT NOT NULL, proposed_by TEXT NOT NULL, decision TEXT NOT NULL, reason TEXT, result_json TEXT,
  UNIQUE(run_id, step_key, attempt, call_index));
CREATE TABLE IF NOT EXISTS action(id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES run(id),
  step_key TEXT NOT NULL, tool_id TEXT NOT NULL, tool_version TEXT NOT NULL, args_json TEXT NOT NULL,
  args_digest TEXT NOT NULL, policy_version INTEGER NOT NULL, idempotency_key TEXT UNIQUE NOT NULL,
  intent_json TEXT NOT NULL, intent_digest TEXT NOT NULL, expires_at REAL NOT NULL,
  state TEXT NOT NULL, created_at REAL NOT NULL, UNIQUE(run_id, step_key));
CREATE TABLE IF NOT EXISTS approval(id TEXT PRIMARY KEY, action_id TEXT UNIQUE NOT NULL REFERENCES action(id),
  actor_id TEXT, intent_digest TEXT NOT NULL, decision TEXT, reason TEXT, decided_at REAL,
  signature TEXT, consumed_at REAL);
CREATE TABLE IF NOT EXISTS receipt(action_id TEXT PRIMARY KEY REFERENCES action(id), result_json TEXT NOT NULL,
  effect_status TEXT NOT NULL, storage_key TEXT NOT NULL, sha256 TEXT NOT NULL, verified_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS event(run_id TEXT NOT NULL, seq INTEGER NOT NULL, kind TEXT NOT NULL,
  ts REAL NOT NULL, actor TEXT NOT NULL, node TEXT NOT NULL, payload_json TEXT NOT NULL,
  payload_digest TEXT NOT NULL, prev_hash TEXT NOT NULL, hash TEXT NOT NULL, PRIMARY KEY(run_id, seq));
CREATE TABLE IF NOT EXISTS idempotency(workspace_id TEXT NOT NULL, route TEXT NOT NULL, key TEXT NOT NULL,
  request_digest TEXT NOT NULL, response_json TEXT NOT NULL, created_at REAL NOT NULL,
  PRIMARY KEY(workspace_id, route, key));
"""

SCHEMA_V2 = """
ALTER TABLE user ADD COLUMN password_hash TEXT;
ALTER TABLE user ADD COLUMN disabled INTEGER NOT NULL DEFAULT 0;
ALTER TABLE run ADD COLUMN active_ms INTEGER NOT NULL DEFAULT 0;
ALTER TABLE run ADD COLUMN fork_node TEXT;
ALTER TABLE step ADD COLUMN copied_from TEXT;
ALTER TABLE step ADD COLUMN started_at REAL;
ALTER TABLE step ADD COLUMN finished_at REAL;
ALTER TABLE artifact ADD COLUMN revoked_at REAL;
ALTER TABLE workspace ADD COLUMN state TEXT NOT NULL DEFAULT 'active';
CREATE TABLE IF NOT EXISTS session(id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES user(id),
  token_hash TEXT UNIQUE NOT NULL, csrf TEXT NOT NULL, created_at REAL NOT NULL, expires_at REAL NOT NULL,
  revoked_at REAL);
CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, actor TEXT NOT NULL,
  workspace_id TEXT, kind TEXT NOT NULL, detail_json TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS draft(id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL REFERENCES workspace(id),
  name TEXT NOT NULL, revision INTEGER NOT NULL, body TEXT NOT NULL, base_version TEXT,
  updated_by TEXT NOT NULL, updated_at REAL NOT NULL, UNIQUE(workspace_id, name));
CREATE TABLE IF NOT EXISTS memory_item(id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL REFERENCES workspace(id),
  run_id TEXT, source_ref TEXT NOT NULL, title TEXT NOT NULL, content TEXT NOT NULL, digest TEXT NOT NULL,
  classification TEXT NOT NULL, created_by TEXT NOT NULL, created_at REAL NOT NULL, expires_at REAL,
  deleted_at REAL);
CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(content, title, item_id UNINDEXED,
  workspace_id UNINDEXED);
CREATE TABLE IF NOT EXISTS checkpoint(run_id TEXT PRIMARY KEY REFERENCES run(id), last_seq INTEGER NOT NULL,
  state_digest TEXT NOT NULL, projection_json TEXT NOT NULL, reducer TEXT NOT NULL, updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS tombstone(id INTEGER PRIMARY KEY AUTOINCREMENT, workspace_id TEXT NOT NULL,
  kind TEXT NOT NULL, ref TEXT NOT NULL, reason TEXT NOT NULL, ts REAL NOT NULL);
CREATE TABLE IF NOT EXISTS evaluation(id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL, corpus TEXT NOT NULL,
  split TEXT NOT NULL, model TEXT NOT NULL, created_at REAL NOT NULL, summary_json TEXT NOT NULL,
  rows_json TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_step_run ON step(run_id, status);
CREATE INDEX IF NOT EXISTS idx_run_ws ON run(workspace_id, state);
"""

MIGRATIONS: list[tuple[int, str]] = [(1, SCHEMA), (2, SCHEMA_V2)]
SCHEMA_VERSION = MIGRATIONS[-1][0]
SESSION_SECONDS = 8 * 3600

TERMINAL_RUN = {"SUCCEEDED", "FAILED", "CANCELLED", "NEEDS_RECONCILIATION"}
ACTIVE_RUN = ("QUEUED", "RUNNING", "PAUSED")


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class Store:
    def __init__(self, home: str | Path):
        self.home = Path(home)
        self.home.mkdir(parents=True, exist_ok=True)
        (self.home / "blobs").mkdir(exist_ok=True)
        (self.home / "outputs").mkdir(exist_ok=True)
        (self.home / "staging").mkdir(exist_ok=True)
        self.db_path = self.home / "agentfoundry.db"
        self.conn = sqlite3.connect(self.db_path, timeout=30, isolation_level=None,
                                    check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.applied = self.migrate()
        self._key = self._server_key()

    # ----- schema migrations -------------------------------------------------------------------
    def schema_version(self) -> int:
        has_meta = self.conn.execute("SELECT name FROM sqlite_master WHERE name='meta'").fetchone()
        row = self.conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone() if has_meta else None
        if row is not None:
            return int(row["value"])
        # A beta database has tables but never recorded a version: it is version 1.
        return 1 if self.conn.execute("SELECT name FROM sqlite_master WHERE name='run'").fetchone() else 0

    def migrate(self) -> list[int]:
        """Apply ordered migrations, each in its own transaction. Unknown future versions stop."""
        current = self.schema_version()
        if current > SCHEMA_VERSION:
            raise RuntimeError(f"database schema {current} is newer than this build ({SCHEMA_VERSION}); "
                               "refusing to run")
        applied = []
        for version, script in MIGRATIONS:
            if version <= current:
                continue
            statements = [s.strip() for s in script.split(";") if s.strip()]
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                for stmt in statements:
                    self.conn.execute(stmt)
                self.conn.execute("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
                self.conn.execute("INSERT OR REPLACE INTO meta VALUES('schema_version', ?)", (str(version),))
            except BaseException:
                self.conn.execute("ROLLBACK")
                raise
            self.conn.execute("COMMIT")
            applied.append(version)
        return applied

    # ----- basics -----------------------------------------------------------------------
    def close(self) -> None:
        self.conn.close()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield self.conn
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        else:
            self.conn.execute("COMMIT")

    def one(self, sql: str, *args: Any) -> sqlite3.Row | None:
        return self.conn.execute(sql, args).fetchone()

    def all(self, sql: str, *args: Any) -> list[sqlite3.Row]:
        return self.conn.execute(sql, args).fetchall()

    def _server_key(self) -> bytes:
        path = self.home / "server.key"
        if not path.exists():
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as fh:
                fh.write(secrets.token_hex(32))
        return bytes.fromhex(path.read_text().strip())

    def sign(self, *parts: str) -> str:
        return hmac.new(self._key, "|".join(parts).encode(), hashlib.sha256).hexdigest()

    def verify_sig(self, sig: str | None, *parts: str) -> bool:
        return bool(sig) and hmac.compare_digest(sig, self.sign(*parts))

    # ----- workspace, users, roles ----------------------------------------------------------
    def bootstrap(self, workspace: str = "demo", user: str = "local") -> tuple[str, str, str | None]:
        """Create the workspace and a local user holding admin, operator and reviewer once.

        Returns (workspace_id, user_id, token). The token is only returned the first time.
        """
        ws = self.one("SELECT id FROM workspace WHERE name=?", workspace)
        token = None
        with self.tx() as c:
            if ws is None:
                ws_id = new_id("ws")
                c.execute("INSERT INTO workspace(id,name,created_at) VALUES(?,?,?)", (ws_id, workspace, time.time()))
                c.execute("INSERT INTO policy(workspace_id,revision,body) VALUES(?,?,?)",
                          (ws_id, 1, json.dumps({"write_tools_need_approval": True,
                                                 "approval_expiry_minutes": 1440})))
            else:
                ws_id = ws["id"]
            u = c.execute("SELECT id FROM user WHERE name=?", (user,)).fetchone()
            if u is None:
                uid = new_id("u")
                token = secrets.token_urlsafe(24)
                c.execute("INSERT INTO user(id,name,kind,token_hash) VALUES(?,?,?,?)",
                          (uid, user, "human", hash_token(token)))
                for role in ("admin", "operator", "reviewer"):
                    c.execute("INSERT OR IGNORE INTO membership VALUES(?,?,?)", (ws_id, uid, role))
            else:
                uid = u["id"]
        return ws_id, uid, token

    def add_user(self, workspace_id: str, name: str, roles: list[str], kind: str = "human") -> tuple[str, str]:
        token = secrets.token_urlsafe(24)
        uid = new_id("u")
        with self.tx() as c:
            c.execute("INSERT INTO user(id,name,kind,token_hash) VALUES(?,?,?,?)", (uid, name, kind, hash_token(token)))
            for role in roles:
                if role not in ROLES:
                    raise ValueError(f"unknown role {role}")
                c.execute("INSERT INTO membership VALUES(?,?,?)", (workspace_id, uid, role))
        return uid, token

    def revoke_role(self, workspace_id: str, user_id: str, role: str) -> None:
        with self.tx() as c:
            c.execute("DELETE FROM membership WHERE workspace_id=? AND user_id=? AND role=?", (workspace_id, user_id, role))

    def user_by_token(self, token: str) -> sqlite3.Row | None:
        return self.one("SELECT * FROM user WHERE token_hash=? AND disabled=0", hash_token(token))

    def roles(self, workspace_id: str, user_id: str) -> set[str]:
        return {r["role"] for r in self.all("SELECT role FROM membership WHERE workspace_id=? AND user_id=?",
                                            workspace_id, user_id)}

    def workspace_id(self, name: str) -> str:
        row = self.one("SELECT id FROM workspace WHERE name=?", name)
        if row is None:
            raise KeyError(f"no workspace named {name!r}; run 'agentfoundry init'")
        return row["id"]

    def policy_revision(self, workspace_id: str) -> int:
        return self.one("SELECT revision FROM policy WHERE workspace_id=?", workspace_id)["revision"]

    def bump_policy(self, workspace_id: str) -> int:
        with self.tx() as c:
            c.execute("UPDATE policy SET revision=revision+1 WHERE workspace_id=?", (workspace_id,))
        return self.policy_revision(workspace_id)

    # ----- artifacts ------------------------------------------------------------------------
    def blob_path(self, sha: str) -> Path:
        return self.home / "blobs" / sha[:2] / sha

    def put_artifact(self, workspace_id: str, data: bytes, title: str, media_type: str = "text/markdown",
                     classification: str = "input") -> str:
        if len(data) > MAX_INPUT_ARTIFACT:
            raise ValueError(f"artifact larger than {MAX_INPUT_ARTIFACT} bytes is rejected, not truncated")
        data.decode("utf-8")  # text artifacts only in the beta
        sha = sha256_bytes(data)
        existing = self.one("SELECT id, revoked_at FROM artifact WHERE workspace_id=? AND sha256=?", workspace_id, sha)
        if existing and existing["revoked_at"] is None:
            return existing["id"]
        path = self.blob_path(sha)
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.home / "staging" / f"blob-{secrets.token_hex(8)}"
            with open(tmp, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            if sha256_bytes(tmp.read_bytes()) != sha:
                tmp.unlink()
                raise OSError("blob verification failed")
            os.replace(tmp, path)
        art_id = f"a_{sha[:12]}"
        with self.tx() as c:
            c.execute("DELETE FROM artifact WHERE id=? AND revoked_at IS NOT NULL", (f"a_{sha[:12]}",))
            c.execute("INSERT OR IGNORE INTO artifact(id, workspace_id, sha256, media_type, size, title, "
                      "classification, storage_key, created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                      (art_id, workspace_id, sha, media_type, len(data), title, classification,
                       str(path.relative_to(self.home)), time.time()))
        return art_id

    def artifact(self, workspace_id: str, art_id: str) -> sqlite3.Row | None:
        return self.one("SELECT * FROM artifact WHERE id=? AND workspace_id=?", art_id, workspace_id)

    def read_artifact(self, workspace_id: str, art_id: str) -> bytes:
        row = self.artifact(workspace_id, art_id)
        if row is None:
            raise KeyError("artifact not found in this workspace")
        if row["revoked_at"] is not None:
            raise KeyError("artifact was removed by the retention policy")
        data = (self.home / row["storage_key"]).read_bytes()
        if sha256_bytes(data) != row["sha256"]:
            raise OSError("artifact digest mismatch")
        return data

    # ----- workflows ------------------------------------------------------------------------
    def publish_version(self, workspace_id: str, user_id: str, canonical: dict, ir: dict,
                        source_digest: str) -> tuple[str, bool]:
        """Store an immutable version. Returns (version_id, created)."""
        with self.tx() as c:
            wf = c.execute("SELECT id FROM workflow WHERE workspace_id=? AND name=?",
                           (workspace_id, canonical["name"])).fetchone()
            if wf is None:
                wf_id = new_id("wf")
                c.execute("INSERT INTO workflow VALUES(?,?,?)", (wf_id, workspace_id, canonical["name"]))
            else:
                wf_id = wf["id"]
            row = c.execute("SELECT id FROM workflow_version WHERE workflow_id=? AND sha256=?",
                            (wf_id, source_digest)).fetchone()
            if row:
                return row["id"], False
            parent = c.execute("SELECT id FROM workflow_version WHERE workflow_id=? ORDER BY created_at DESC LIMIT 1",
                               (wf_id,)).fetchone()
            vid = f"v_{source_digest[:12]}"
            c.execute("INSERT INTO workflow_version VALUES(?,?,?,?,?,?,?,?,?,?)",
                      (vid, wf_id, parent["id"] if parent else None, canonical["schema_version"],
                       canonical_bytes(canonical).decode(), source_digest, json.dumps(ir), ir["compiler"],
                       user_id, time.time()))
        return vid, True

    def version(self, workspace_id: str, version_id: str) -> sqlite3.Row | None:
        return self.one("""SELECT v.*, w.name AS workflow_name FROM workflow_version v
                           JOIN workflow w ON w.id=v.workflow_id WHERE v.id=? AND w.workspace_id=?""",
                        version_id, workspace_id)

    # ----- events -----------------------------------------------------------------------------
    def append_event(self, c: sqlite3.Connection, run_id: str, kind: str, ts: float, actor: str,
                     node: str, payload: dict) -> int:
        """Append inside an open transaction (the run row is the lock)."""
        run = c.execute("SELECT seq, head_hash FROM run WHERE id=?", (run_id,)).fetchone()
        seq = run["seq"] + 1
        pdig = digest(payload)
        h = sha256_bytes(canonical_bytes({"run": run_id, "seq": seq, "kind": kind, "ts": round(ts, 3),
                                          "actor": actor, "node": node, "payload": pdig,
                                          "prev": run["head_hash"]}))
        c.execute("INSERT INTO event VALUES(?,?,?,?,?,?,?,?,?,?)",
                  (run_id, seq, kind, round(ts, 3), actor, node, json.dumps(payload, sort_keys=True), pdig,
                   run["head_hash"], h))
        c.execute("UPDATE run SET seq=?, head_hash=?, updated_at=? WHERE id=?", (seq, h, ts, run_id))
        return seq

    def events(self, run_id: str, after: int = 0) -> list[sqlite3.Row]:
        return self.all("SELECT * FROM event WHERE run_id=? AND seq>? ORDER BY seq", run_id, after)

    def verify_chain(self, run_id: str) -> tuple[bool, str]:
        prev = ""
        rows = self.events(run_id)
        for r in rows:
            if r["prev_hash"] != prev or digest(json.loads(r["payload_json"])) != r["payload_digest"]:
                return False, f"break at seq {r['seq']}"
            h = sha256_bytes(canonical_bytes({"run": run_id, "seq": r["seq"], "kind": r["kind"], "ts": r["ts"],
                                              "actor": r["actor"], "node": r["node"],
                                              "payload": r["payload_digest"], "prev": prev}))
            if h != r["hash"]:
                return False, f"hash mismatch at seq {r['seq']}"
            prev = h
        head = self.one("SELECT head_hash FROM run WHERE id=?", run_id)["head_hash"]
        if head != prev:
            return False, "head does not match the last event"
        return True, f"{len(rows)} events, head {prev[:16]}"

    def rotate_token(self, user_id: str) -> str:
        token = secrets.token_urlsafe(24)
        with self.tx() as c:
            c.execute("UPDATE user SET token_hash=? WHERE id=?", (hash_token(token), user_id))
        return token

    # ----- passwords, sessions, audit (plan capability C01) -------------------------------------
    def set_password(self, user_id: str, password: str) -> None:
        if not isinstance(password, str) or len(password) < 10:
            raise ValueError("passwords need at least 10 characters")
        with self.tx() as c:
            c.execute("UPDATE user SET password_hash=? WHERE id=?", (hash_password(password), user_id))
            c.execute("UPDATE session SET revoked_at=? WHERE user_id=? AND revoked_at IS NULL", (time.time(), user_id))

    def login(self, name: str, password: str, now: float | None = None) -> tuple[str, str, str] | None:
        """Check a password; on success return (session_token, csrf_token, user_id). Same timing on failure."""
        now = now or time.time()
        user = self.one("SELECT * FROM user WHERE name=? AND kind='human' AND disabled=0", name)
        stored = user["password_hash"] if user is not None and user["password_hash"] else _DUMMY_HASH
        ok = verify_password(password, stored)
        if user is None or not user["password_hash"] or not ok:
            return None
        token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(24)
        with self.tx() as c:
            c.execute("INSERT INTO session(id,user_id,token_hash,csrf,created_at,expires_at) VALUES(?,?,?,?,?,?)",
                      (new_id("ses"), user["id"], hash_token(token), csrf, now, now + SESSION_SECONDS))
        self.audit(user["id"], None, "session.login", {})
        return token, csrf, user["id"]

    def session(self, token: str, now: float | None = None) -> sqlite3.Row | None:
        now = now or time.time()
        return self.one("""SELECT s.*, u.name, u.kind FROM session s JOIN user u ON u.id=s.user_id
                           WHERE s.token_hash=? AND s.revoked_at IS NULL AND s.expires_at>? AND u.disabled=0""",
                        hash_token(token), now)

    def logout(self, token: str) -> None:
        with self.tx() as c:
            c.execute("UPDATE session SET revoked_at=? WHERE token_hash=?", (time.time(), hash_token(token)))

    def revoke_sessions(self, user_id: str) -> int:
        with self.tx() as c:
            return c.execute("UPDATE session SET revoked_at=? WHERE user_id=? AND revoked_at IS NULL",
                             (time.time(), user_id)).rowcount

    def audit(self, actor: str, workspace_id: str | None, kind: str, detail: dict) -> None:
        with self.tx() as c:
            c.execute("INSERT INTO audit(ts,actor,workspace_id,kind,detail_json) VALUES(?,?,?,?,?)",
                      (time.time(), actor, workspace_id, kind, json.dumps(detail, sort_keys=True)))

    def audit_log(self, workspace_id: str, limit: int = 100) -> list[dict]:
        return [dict(r) | {"detail": json.loads(r["detail_json"])} for r in
                self.all("SELECT * FROM audit WHERE workspace_id=? OR workspace_id IS NULL ORDER BY id DESC LIMIT ?",
                         workspace_id, limit)]

    def grant_role(self, workspace_id: str, user_id: str, role: str, actor: str) -> None:
        if role not in ROLES:
            raise ValueError(f"unknown role {role}")
        with self.tx() as c:
            c.execute("INSERT OR IGNORE INTO membership VALUES(?,?,?)", (workspace_id, user_id, role))
        self.audit(actor, workspace_id, "membership.granted", {"user": user_id, "role": role})

    def change_role(self, workspace_id: str, user_id: str, role: str, actor: str) -> int:
        """Remove a role. Sessions of that user are revoked so stale authority cannot linger."""
        admins = self.one("SELECT COUNT(*) AS n FROM membership WHERE workspace_id=? AND role='admin'",
                          workspace_id)["n"]
        if role == "admin" and admins <= 1 and "admin" in self.roles(workspace_id, user_id):
            raise ValueError("cannot remove the last admin of a workspace")
        self.revoke_role(workspace_id, user_id, role)
        n = self.revoke_sessions(user_id)
        self.audit(actor, workspace_id, "membership.revoked", {"user": user_id, "role": role, "sessions_revoked": n})
        return n

    def members(self, workspace_id: str) -> list[dict]:
        out: dict[str, dict] = {}
        for r in self.all("""SELECT u.id, u.name, u.kind, u.disabled, m.role FROM membership m JOIN user u
                             ON u.id=m.user_id WHERE m.workspace_id=? ORDER BY u.name, m.role""", workspace_id):
            out.setdefault(r["id"], {"id": r["id"], "name": r["name"], "kind": r["kind"],
                                     "disabled": bool(r["disabled"]), "roles": []})["roles"].append(r["role"])
        return list(out.values())

    def create_workspace(self, name: str, admin_user_id: str) -> str:
        if not name or len(name) > 40 or not name.replace("-", "").replace("_", "").isalnum():
            raise ValueError("workspace names are 1-40 letters, digits, '-' or '_'")
        ws_id = new_id("ws")
        with self.tx() as c:
            c.execute("INSERT INTO workspace(id,name,created_at) VALUES(?,?,?)", (ws_id, name, time.time()))
            c.execute("INSERT INTO policy(workspace_id,revision,body) VALUES(?,?,?)",
                      (ws_id, 1, json.dumps({"write_tools_need_approval": True, "approval_expiry_minutes": 1440})))
            for role in ("admin", "operator", "reviewer"):
                c.execute("INSERT INTO membership VALUES(?,?,?)", (ws_id, admin_user_id, role))
        self.audit(admin_user_id, ws_id, "workspace.created", {"name": name})
        return ws_id

    def workspaces_for(self, user_id: str) -> list[dict]:
        return [dict(r) for r in self.all("""SELECT DISTINCT w.id, w.name, w.state FROM workspace w
                                             JOIN membership m ON m.workspace_id=w.id WHERE m.user_id=?
                                             ORDER BY w.name""", user_id)]

    # ----- drafts (optimistic revisions) ---------------------------------------------------------
    def save_draft(self, workspace_id: str, name: str, body: str, user_id: str,
                   expected_revision: int | None) -> dict:
        now = time.time()
        with self.tx() as c:
            row = c.execute("SELECT * FROM draft WHERE workspace_id=? AND name=?", (workspace_id, name)).fetchone()
            if row is None:
                if expected_revision not in (None, 0):
                    raise DraftConflict(f"draft {name!r} does not exist at revision {expected_revision}")
                c.execute("INSERT INTO draft(id,workspace_id,name,revision,body,updated_by,updated_at) "
                          "VALUES(?,?,?,?,?,?,?)", (new_id("dr"), workspace_id, name, 1, body, user_id, now))
                return {"name": name, "revision": 1}
            if expected_revision != row["revision"]:
                raise DraftConflict(f"draft {name!r} is at revision {row['revision']}, "
                                      f"you edited revision {expected_revision}")
            c.execute("UPDATE draft SET revision=revision+1, body=?, updated_by=?, updated_at=? WHERE id=?",
                      (body, user_id, now, row["id"]))
            return {"name": name, "revision": row["revision"] + 1}

    def drafts(self, workspace_id: str) -> list[dict]:
        return [dict(r) for r in self.all("SELECT name, revision, updated_by, updated_at FROM draft "
                                          "WHERE workspace_id=? ORDER BY name", workspace_id)]

    def draft(self, workspace_id: str, name: str) -> sqlite3.Row | None:
        return self.one("SELECT * FROM draft WHERE workspace_id=? AND name=?", workspace_id, name)

    # ----- durable memory (plan capability C09) --------------------------------------------------
    def memory_save(self, workspace_id: str, user_id: str, title: str, content: str, source_ref: str,
                    classification: str = "internal", run_id: str | None = None,
                    ttl_days: int | None = None) -> str:
        if "operator" not in self.roles(workspace_id, user_id):
            raise PermissionError("you need the operator role to save memory")
        if not 1 <= len(content) <= 4000 or not 1 <= len(title) <= 120:
            raise ValueError("memory needs a title (1-120) and content (1-4000 characters)")
        dg = sha256_bytes((workspace_id + "\n" + content).encode())
        mid = f"m{dg[:11]}"
        now = time.time()
        with self.tx() as c:
            existing = c.execute("SELECT id, deleted_at FROM memory_item WHERE id=?", (mid,)).fetchone()
            if existing is not None and existing["deleted_at"] is None:
                return mid
            if existing is not None:
                c.execute("DELETE FROM memory_item WHERE id=?", (mid,))
            c.execute("""INSERT INTO memory_item(id,workspace_id,run_id,source_ref,title,content,digest,classification,
                         created_by,created_at,expires_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                      (mid, workspace_id, run_id, source_ref[:200], title, content, dg, classification, user_id, now,
                       now + ttl_days * 86400 if ttl_days else None))
            c.execute("INSERT INTO memory_fts(content,title,item_id,workspace_id) VALUES(?,?,?,?)",
                      (content, title, mid, workspace_id))
        self.audit(user_id, workspace_id, "memory.saved", {"id": mid, "source": source_ref[:200]})
        return mid

    def memory_search(self, workspace_id: str, query: str, limit: int = 3, now: float | None = None) -> list[dict]:
        """BM25 over title and content; ties broken by id so results are stable."""
        now = now or time.time()
        words = [w for w in __import__("re").findall(r"[A-Za-z0-9]+", query.lower()) if len(w) > 2][:12]
        if not words:
            return []
        match = " OR ".join(f'"{w}"' for w in words)
        rows = self.all("""SELECT m.id, m.title, m.content, m.source_ref, bm25(memory_fts) AS score
                           FROM memory_fts JOIN memory_item m ON m.id=memory_fts.item_id
                           WHERE memory_fts MATCH ? AND memory_fts.workspace_id=? AND m.deleted_at IS NULL
                           AND (m.expires_at IS NULL OR m.expires_at>?) ORDER BY score, m.id LIMIT ?""",
                        match, workspace_id, now, max(1, min(limit, 10)))
        return [{"id": r["id"], "title": r["title"], "text": f"{r['title']}: {r['content']}"[:600],
                 "source_ref": r["source_ref"], "score": round(-r["score"], 4)} for r in rows]

    def memory_list(self, workspace_id: str) -> list[dict]:
        return [dict(r) for r in self.all("""SELECT id, title, source_ref, classification, created_by, created_at,
                                             expires_at FROM memory_item WHERE workspace_id=? AND deleted_at IS NULL
                                             ORDER BY created_at DESC, id""", workspace_id)]

    def memory_delete(self, workspace_id: str, mid: str, user_id: str, reason: str = "deleted by user") -> bool:
        if "admin" not in self.roles(workspace_id, user_id) and "operator" not in self.roles(workspace_id, user_id):
            raise PermissionError("you need the operator role to delete memory")
        with self.tx() as c:
            n = c.execute("UPDATE memory_item SET deleted_at=?, content='' WHERE id=? AND workspace_id=? "
                          "AND deleted_at IS NULL", (time.time(), mid, workspace_id)).rowcount
            c.execute("DELETE FROM memory_fts WHERE item_id=?", (mid,))
            if n:
                c.execute("INSERT INTO tombstone(workspace_id,kind,ref,reason,ts) VALUES(?,?,?,?,?)",
                          (workspace_id, "memory", mid, reason, time.time()))
        if n:
            self.audit(user_id, workspace_id, "memory.deleted", {"id": mid})
        return bool(n)

    def tombstones(self, workspace_id: str) -> list[dict]:
        return [dict(r) for r in self.all("SELECT kind, ref, reason, ts FROM tombstone WHERE workspace_id=? "
                                          "ORDER BY id", workspace_id)]


# ----- password hashing ---------------------------------------------------------------------------
SCRYPT = {"n": 2 ** 14, "r": 8, "p": 1}


def hash_password(password: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, n=SCRYPT["n"], r=SCRYPT["r"], p=SCRYPT["p"], dklen=32)
    return f"scrypt${SCRYPT['n']}${SCRYPT['r']}${SCRYPT['p']}${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        _, n, r, p, salt, want = stored.split("$")
        dk = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=int(n), r=int(r), p=int(p), dklen=32)
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(dk.hex(), want)


_DUMMY_HASH = hash_password("not-a-real-password", b"0123456789abcdef")


class DraftConflict(Exception):
    """An optimistic revision check failed."""
