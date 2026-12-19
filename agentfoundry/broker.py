"""Policy broker, approvals and the owned-artifact publisher (plan capabilities C09-C11).

Deny by default. A read is allowed only for a registered PURE_READ tool that the task declared,
with valid arguments, on an artifact that belongs to the run's inputs. A write needs an approval
bound to the exact arguments digest, given by a human reviewer, unexpired, unconsumed, under the
same policy revision. The broker then issues a short-lived dispatch ticket that the publisher
checks before it writes anything.
"""

from __future__ import annotations

import json
import os
import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agentfoundry.canonical import digest, sha256_bytes
from agentfoundry.schemas import validate
from agentfoundry.store import Store
from agentfoundry.tools import REGISTRY, EffectClass


@dataclass
class Decision:
    allowed: bool
    reason: str


def check_read(tool_id: str, args: Any, declared: list[str], allowed_artifacts: set[str]) -> Decision:
    spec = REGISTRY.get(tool_id)
    if spec is None:
        return Decision(False, "TOOL_UNKNOWN")
    if spec.effect is not EffectClass.PURE_READ:
        return Decision(False, "WRITE_NOT_ALLOWED_HERE")
    if tool_id not in declared:
        return Decision(False, "TOOL_NOT_DECLARED")
    if not isinstance(args, dict) or validate(args, spec.args_schema):
        return Decision(False, "ARGS_INVALID")
    if "artifact_id" in args and args["artifact_id"] not in allowed_artifacts:
        return Decision(False, "RESOURCE_NOT_IN_RUN")
    return Decision(True, "ALLOWED")


class ApprovalError(Exception):
    def __init__(self, code: str, message: str, status: int = 409):
        super().__init__(message)
        self.code, self.status = code, status


def decide(store: Store, approval_id: str, user_id: str, intent_digest: str, decision: str,
           now: float, reason: str = "") -> dict[str, Any]:
    """Record a reviewer's decision. The intent digest must match what they were shown."""
    if decision not in ("approve", "deny"):
        raise ApprovalError("BAD_DECISION", "decision must be approve or deny", 400)
    with store.tx() as c:
        row = c.execute("""SELECT ap.*, ac.run_id, ac.policy_version, ac.expires_at, ac.state AS action_state,
                                  r.workspace_id, r.state AS run_state, r.cancel_requested
                           FROM approval ap JOIN action ac ON ac.id=ap.action_id JOIN run r ON r.id=ac.run_id
                           WHERE ap.id=?""", (approval_id,)).fetchone()
        if row is None:
            raise ApprovalError("NOT_FOUND", "no such approval", 404)
        user = c.execute("SELECT * FROM user WHERE id=?", (user_id,)).fetchone()
        roles = {r["role"] for r in c.execute("SELECT role FROM membership WHERE workspace_id=? AND user_id=?",
                                              (row["workspace_id"], user_id))}
        if user is None or not roles:
            raise ApprovalError("NOT_FOUND", "no such approval", 404)  # conceal other workspaces
        if user["kind"] != "human":
            raise ApprovalError("NOT_HUMAN", "only a human reviewer can decide; a model cannot approve", 403)
        if "reviewer" not in roles:
            raise ApprovalError("FORBIDDEN", "you need the reviewer role to decide approvals", 403)
        if row["decision"] is not None:
            raise ApprovalError("ALREADY_DECIDED", f"already {row['decision']}")
        if row["cancel_requested"] or row["run_state"] != "WAITING_APPROVAL":
            raise ApprovalError("RUN_NOT_WAITING", "the run is not waiting for this approval")
        if intent_digest != row["intent_digest"]:
            raise ApprovalError("STALE_INTENT", "the action changed since you looked; refresh and review again")
        if now > row["expires_at"]:
            raise ApprovalError("EXPIRED", "this approval request has expired")
        rev = c.execute("SELECT revision FROM policy WHERE workspace_id=?", (row["workspace_id"],)).fetchone()["revision"]
        if rev != row["policy_version"]:
            raise ApprovalError("POLICY_CHANGED", "policy changed since the request; the run must be restarted")
        value = "approved" if decision == "approve" else "denied"
        sig = store.sign(approval_id, row["intent_digest"], user_id, value)
        c.execute("UPDATE approval SET actor_id=?, decision=?, reason=?, decided_at=?, signature=? WHERE id=?",
                  (user_id, value, reason[:300], now, sig, approval_id))
        c.execute("UPDATE action SET state=? WHERE id=?", ("APPROVED" if value == "approved" else "DENIED", row["action_id"]))
        store.append_event(c, row["run_id"], "approval.decided", now, user_id, "",
                           {"approval": approval_id, "decision": value, "intent_digest": row["intent_digest"]})
    return {"approval": approval_id, "decision": value, "run_id": row["run_id"]}


def authorize_effect(store: Store, c, run: Any, step_key: str, epoch: int, args: dict, now: float) -> tuple[Any, str]:
    """Inside the caller's transaction: check and consume the approval, return (action, ticket)."""
    action = c.execute("SELECT * FROM action WHERE run_id=? AND step_key=?", (run["id"], step_key)).fetchone()
    if action is None:
        raise ApprovalError("NO_ACTION", "no approved action exists for this step", 403)
    if digest(args) != action["args_digest"]:
        c.execute("UPDATE action SET state='INVALIDATED' WHERE id=?", (action["id"],))
        raise ApprovalError("ARGS_CHANGED", "arguments differ from what the reviewer approved", 403)
    ap = c.execute("SELECT * FROM approval WHERE action_id=?", (action["id"],)).fetchone()
    if ap is None or ap["decision"] != "approved":
        raise ApprovalError("NOT_APPROVED", "the action has not been approved", 403)
    if not store.verify_sig(ap["signature"], ap["id"], ap["intent_digest"], ap["actor_id"], "approved"):
        raise ApprovalError("BAD_SIGNATURE", "approval record failed its integrity check", 403)
    if ap["intent_digest"] != action["intent_digest"]:
        raise ApprovalError("STALE_INTENT", "approval was for a different intent", 403)
    if ap["consumed_at"] is not None:
        raise ApprovalError("CONSUMED", "approval was already used once", 403)
    if now > action["expires_at"]:
        raise ApprovalError("EXPIRED", "approval expired before dispatch", 403)
    rev = c.execute("SELECT revision FROM policy WHERE workspace_id=?", (run["workspace_id"],)).fetchone()["revision"]
    if rev != action["policy_version"]:
        raise ApprovalError("POLICY_CHANGED", "policy changed after approval", 403)
    roles = {r["role"] for r in c.execute("SELECT role FROM membership WHERE workspace_id=? AND user_id=?",
                                          (run["workspace_id"], ap["actor_id"]))}
    if "reviewer" not in roles:
        raise ApprovalError("REVIEWER_REVOKED", "the approver no longer holds the reviewer role", 403)
    c.execute("UPDATE approval SET consumed_at=? WHERE id=?", (now, ap["id"]))
    c.execute("UPDATE action SET state='DISPATCHED' WHERE id=?", (action["id"],))
    expiry = f"{now + 60:.3f}"
    ticket = f"{expiry}:" + store.sign("ticket", run["id"], step_key, str(epoch), action["id"], expiry)
    return action, ticket


def output_key(workspace_id: str, name: str, sha: str) -> str:
    """Deterministic, action-bound object key. The server picks it; the model never sees a path."""
    return f"outputs/{workspace_id}/{name}-{sha[:12]}.md"


class StorageConflict(Exception):
    pass


def publish(store: Store, run_id: str, step_key: str, epoch: int, action: Any, ticket: str, data: bytes,
            now: float, crash_hook=None) -> dict[str, Any]:
    expiry, _, sig = ticket.partition(":")
    if not store.verify_sig(sig, "ticket", run_id, step_key, str(epoch), action["id"], expiry) or now > float(expiry):
        raise ApprovalError("BAD_TICKET", "dispatch ticket invalid or expired", 403)
    args = json.loads(action["args_json"])
    sha = sha256_bytes(data)
    if sha != args["report_sha256"]:
        raise ApprovalError("ARGS_CHANGED", "report bytes differ from the approved digest", 403)
    run = store.one("SELECT workspace_id FROM run WHERE id=?", run_id)
    key = output_key(run["workspace_id"], args["name"], sha)
    final = store.home / key
    final.parent.mkdir(parents=True, exist_ok=True)
    if final.exists():
        if sha256_bytes(final.read_bytes()) != sha:
            raise StorageConflict(f"{key} exists with different content; refusing to overwrite")
        status = "already_present"
    else:
        tmp = store.home / "staging" / f"pub-{secrets.token_hex(8)}"
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if sha256_bytes(Path(tmp).read_bytes()) != sha:
            tmp.unlink()
            raise StorageConflict("staging verification failed")
        try:
            os.link(tmp, final)  # atomic, and never replaces an existing file
        except FileExistsError:
            tmp.unlink()
            if sha256_bytes(final.read_bytes()) != sha:
                raise StorageConflict(f"{key} appeared with different content")
        else:
            tmp.unlink()
        status = "published"
    if crash_hook:
        crash_hook(f"published:{step_key}")
    return {"report_ref": {"path": key, "sha256": sha, "name": args["name"]}, "effect_status": status}


def reconcile(store: Store, action: Any) -> tuple[str, dict[str, Any] | None]:
    """After a crash mid-effect: is the object there, with the approved bytes?"""
    args = json.loads(action["args_json"])
    run = store.one("SELECT workspace_id FROM run WHERE id=?", action["run_id"])
    key = output_key(run["workspace_id"], args["name"], args["report_sha256"])
    final = store.home / key
    if final.exists() and sha256_bytes(final.read_bytes()) == args["report_sha256"]:
        return "reconciled", {"report_ref": {"path": key, "sha256": args["report_sha256"], "name": args["name"]}}
    return "unknown", None
