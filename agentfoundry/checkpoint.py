"""Run checkpoints rebuilt from the event journal (plan capability C08).

The journal is the source of truth. A checkpoint is a projection of it: run state plus every
step's status and output digest. `rebuild` folds the events with a pure reducer, `save_checkpoint`
stores the result, and `verify_projection` proves three things agree: the journal, the stored
checkpoint, and the live tables.
"""

from __future__ import annotations

import json
from typing import Any

from agentfoundry.canonical import digest
from agentfoundry.store import Store

REDUCER = "af-reducer-1"

_STEP_STATUS = {
    "step.ready": "READY",
    "step.claimed": "LEASED",
    "step.retry": "READY",
    "step.failed": "FAILED_FINAL",
    "step.skipped": "SKIPPED",
    "approval.requested": "WAITING_APPROVAL",
    "lease.reclaimed": "READY",
    "effect.unknown": "UNKNOWN_EFFECT",
    "step.discarded_after_cancel": "CANCELLED",
}
_RUN_STATE = {
    "run.created": "QUEUED",
    "run.succeeded": "SUCCEEDED",
    "run.failed": "FAILED",
    "run.cancelled": "CANCELLED",
    "run.waiting_approval": "WAITING_APPROVAL",
    "run.paused": "PAUSED",
    "effect.unknown": "NEEDS_RECONCILIATION",
}


def reduce(events: list[dict[str, Any]]) -> dict[str, Any]:
    """Pure fold: same events, same projection. No clock, no randomness."""
    state = "NONE"
    steps: dict[str, dict[str, Any]] = {}
    last_seq = 0
    for ev in events:
        kind, node, payload = ev["kind"], ev["node"], ev["payload"]
        last_seq = ev["seq"]
        if kind in _RUN_STATE:
            state = _RUN_STATE[kind]
        elif kind == "run.resumed":
            state = payload.get("to", "RUNNING")
        elif kind == "step.claimed" and state in ("QUEUED", "WAITING_APPROVAL"):
            state = "RUNNING"
        if kind == "step.succeeded":
            steps[node] = {"status": "SUCCEEDED", "output": payload.get("output")}
        elif kind == "step.copied":
            steps[node] = {"status": payload.get("status", "SUCCEEDED"), "output": payload.get("output")}
        elif kind == "effect.reconciled":
            steps.setdefault(node, {"status": "LEASED", "output": None})
        elif kind in _STEP_STATUS:
            cur = steps.setdefault(node, {"status": "READY", "output": None})
            if cur["status"] != "SUCCEEDED":
                cur["status"] = _STEP_STATUS[kind]
    if state == "RUNNING" and any(s["status"] == "WAITING_APPROVAL" for s in steps.values()) \
            and not any(s["status"] in ("READY", "LEASED") for s in steps.values()):
        state = "WAITING_APPROVAL"
    return {"state": state, "last_seq": last_seq, "steps": dict(sorted(steps.items()))}


def _events(store: Store, run_id: str) -> list[dict[str, Any]]:
    return [{"seq": r["seq"], "kind": r["kind"], "node": r["node"], "payload": json.loads(r["payload_json"])}
            for r in store.events(run_id)]


def rebuild(store: Store, run_id: str) -> dict[str, Any]:
    return reduce(_events(store, run_id))


def save_checkpoint(store: Store, run_id: str, now: float) -> dict[str, Any]:
    proj = rebuild(store, run_id)
    with store.tx() as c:
        c.execute("INSERT OR REPLACE INTO checkpoint(run_id,last_seq,state_digest,projection_json,reducer,updated_at) "
                  "VALUES(?,?,?,?,?,?)", (run_id, proj["last_seq"], digest(proj), json.dumps(proj, sort_keys=True),
                                          REDUCER, now))
    return proj


def _live(store: Store, run_id: str) -> dict[str, Any]:
    run = store.one("SELECT state FROM run WHERE id=?", run_id)
    steps = {}
    for s in store.all("SELECT node_id, iter, status, output_digest FROM step WHERE run_id=?", run_id):
        key = f"{s['node_id']}/{s['iter']}" if s["iter"] else s["node_id"]
        steps[key] = {"status": s["status"], "output": s["output_digest"] if s["status"] == "SUCCEEDED" else None}
    return {"state": run["state"], "steps": steps}


def verify_projection(store: Store, run_id: str) -> dict[str, Any]:
    """Compare journal fold, stored checkpoint and live tables on the facts that matter.

    Compared: the run's state, every succeeded step's output digest and every skipped step.
    Transient statuses (READY, LEASED) are not compared: a bulk cancel changes them without one
    event per step, and they carry no result.
    """
    if store.one("SELECT id FROM run WHERE id=?", run_id) is None:
        raise KeyError("no such run")
    proj = rebuild(store, run_id)
    live = _live(store, run_id)
    problems: list[str] = []
    if proj["state"] != live["state"]:
        problems.append(f"run state: journal says {proj['state']}, table says {live['state']}")
    for key, st in live["steps"].items():
        if st["status"] in ("SUCCEEDED", "SKIPPED"):
            got = proj["steps"].get(key)
            if got is None or got["status"] != st["status"] or got["output"] != st["output"]:
                problems.append(f"step {key}: table {st['status']}/{(st['output'] or '-')[:12]}, journal "
                                f"{got['status'] if got else 'missing'}/{((got or {}).get('output') or '-')[:12]}")
    for key, st in proj["steps"].items():
        if st["status"] in ("SUCCEEDED", "SKIPPED") and live["steps"].get(key, {}).get("status") != st["status"]:
            problems.append(f"step {key}: journal says {st['status']}, table disagrees")
    stored = store.one("SELECT * FROM checkpoint WHERE run_id=?", run_id)
    checkpoint_ok = None
    if stored is not None:
        checkpoint_ok = stored["last_seq"] <= proj["last_seq"]
        if stored["last_seq"] == proj["last_seq"] and stored["state_digest"] != digest(proj):
            checkpoint_ok = False
            problems.append("stored checkpoint differs from a fresh fold of the same events")
    return {"run": run_id, "ok": not problems, "state": proj["state"], "events": proj["last_seq"],
            "steps": len(proj["steps"]), "checkpoint_current": checkpoint_ok, "problems": problems[:10]}
