"""Operations shared by the CLI, the HTTP API and the tests."""

from __future__ import annotations

import json
import math
import os
import random
import tempfile
import time
from importlib import resources
from pathlib import Path
from typing import Any

from agentfoundry.compiler import compile_workflow
from agentfoundry.engine import Engine
from agentfoundry.models import RecordedModel, make_model
from agentfoundry.store import Store
from agentfoundry.tools import looks_like_json, note_title, split_passages

TEMPLATES = ("document_synthesis", "single_agent", "structured_data_review", "issue_triage", "eval_team",
             "eval_single", "eval_merge")


def home_dir() -> Path:
    return Path(os.environ.get("AF_HOME", ".agentfoundry"))


def template_text(name: str) -> str:
    return resources.files("agentfoundry").joinpath(f"templates/{name}.json").read_text()


def fixture_notes() -> list[tuple[str, str]]:
    folder = resources.files("agentfoundry").joinpath("fixtures/notes")
    return sorted((p.name, p.read_text()) for p in folder.iterdir() if p.name.endswith(".md"))


SAMPLE_SETS = {"notes": ("fixtures/notes", ".md"), "datasets": ("fixtures/datasets", ".json"),
               "issues": ("fixtures/issues", ".md")}


def fixture_set(name: str) -> list[tuple[str, str]]:
    """Bundled synthetic sample inputs: meeting notes, JSON datasets or issue reports."""
    if name not in SAMPLE_SETS:
        raise KeyError(f"unknown sample set {name!r}; choose from {sorted(SAMPLE_SETS)}")
    folder, ext = SAMPLE_SETS[name]
    root = resources.files("agentfoundry").joinpath(folder)
    return sorted((p.name, p.read_text()) for p in root.iterdir() if p.name.endswith(ext))


def import_notes(store: Store, ws: str, notes: list[tuple[str, str]]) -> list[str]:
    ids = []
    for name, text in notes:
        media = "application/json" if name.endswith(".json") or looks_like_json(text) else "text/markdown"
        ids.append(store.put_artifact(ws, text.encode("utf-8"), note_title(text, name), media_type=media))
    return ids


def publish_workflow(store: Store, ws: str, user: str, source: str | dict) -> tuple[str, dict]:
    res = compile_workflow(source)
    if not res.ok:
        raise ValueError("\n".join(str(d) for d in res.diagnostics))
    vid, _ = store.publish_version(ws, user, res.canonical, res.ir, res.source_digest)
    return vid, res.ir


def pending_approvals(store: Store, ws: str) -> list[dict[str, Any]]:
    rows = store.all("""SELECT ap.id AS approval_id, ac.*, r.workspace_id FROM approval ap
                        JOIN action ac ON ac.id=ap.action_id JOIN run r ON r.id=ac.run_id
                        WHERE r.workspace_id=? AND ap.decision IS NULL AND r.state='WAITING_APPROVAL'
                        ORDER BY ac.expires_at""", ws)
    out = []
    for r in rows:
        intent = json.loads(r["intent_json"])
        args = intent["args"]
        art = store.one("SELECT id FROM artifact WHERE workspace_id=? AND sha256=?", ws, args["report_sha256"])
        preview = store.read_artifact(ws, art["id"]).decode()[:4000] if art else ""
        out.append({"approval_id": r["approval_id"], "action_id": r["id"], "run_id": r["run_id"],
                    "tool": r["tool_id"], "tool_version": r["tool_version"], "args": args,
                    "intent_digest": r["intent_digest"], "policy_revision": r["policy_version"],
                    "target": intent["target"], "effect": intent["effect"], "expires_at": r["expires_at"],
                    "report_artifact": art["id"] if art else None, "preview": preview})
    return out


def run_summary(store: Store, run_id: str) -> dict[str, Any]:
    run = store.one("SELECT * FROM run WHERE id=?", run_id)
    if run is None:
        raise KeyError(f"no run {run_id[:40]}")
    steps = store.all("SELECT node_id, iter, status, attempt, lease_epoch, error_code, error, copied_from FROM step "
                      "WHERE run_id=? ORDER BY topo, CAST(iter AS INTEGER)", run_id)
    ver = store.one("SELECT v.id, w.name FROM workflow_version v JOIN workflow w ON w.id=v.workflow_id WHERE v.id=?",
                    run["version_id"])
    inputs = json.loads(run["inputs_json"])
    receipt = store.one("""SELECT rc.* FROM receipt rc JOIN action ac ON ac.id=rc.action_id WHERE ac.run_id=?""", run_id)
    return {"id": run["id"], "state": run["state"], "version": run["version_id"], "model_profile": run["model_profile"],
            "mode": run["mode"], "parent_run_id": run["parent_run_id"], "used_steps": run["used_steps"],
            "used_tokens": run["used_tokens"], "limits": json.loads(run["limits_json"]),
            "error_code": run["error_code"], "error": run["error"], "events": run["seq"],
            "workflow": ver["name"] if ver else None, "goal": inputs["goal"], "notes": inputs["notes_meta"],
            "active_ms": run["active_ms"], "fork_node": run["fork_node"], "created_at": run["created_at"],
            "steps": [dict(s) for s in steps],
            "published": {"path": receipt["storage_key"], "sha256": receipt["sha256"],
                          "status": receipt["effect_status"]} if receipt else None}


# ----- offline replay ---------------------------------------------------------------------------
def _final_attempts(store: Store, run_id: str) -> dict[str, int]:
    out = {}
    for s in store.all("SELECT node_id, iter, attempt FROM step WHERE run_id=? AND status='SUCCEEDED'", run_id):
        out[f"{s['node_id']}/{s['iter']}" if s["iter"] else s["node_id"]] = s["attempt"]
    return out


def replay(store: Store, run_id: str, tamper: Any = None) -> dict[str, Any]:
    """Re-execute a finished run from its recordings in a scratch store. No model, no writes.

    Compares every step output digest with the original and reports the first divergence.
    """
    run = store.one("SELECT * FROM run WHERE id=?", run_id)
    if run is None:
        raise KeyError("no such run")
    if run["state"] != "SUCCEEDED":
        raise ValueError("only succeeded runs can be replayed in the beta")
    finals = _final_attempts(store, run_id)
    calls = {}
    for c in store.all("SELECT * FROM model_call WHERE run_id=?", run_id):
        if finals.get(c["step_key"]) == c["attempt"]:
            calls[(c["step_key"], c["call_index"])] = dict(c)
    tools = {}
    for t in store.all("SELECT * FROM tool_call WHERE run_id=? AND decision='allowed'", run_id):
        if finals.get(t["step_key"]) == t["attempt"]:
            tools[(t["step_key"], t["call_index"])] = dict(t)
    actions, receipts = {}, {}
    for a in store.all("""SELECT ac.*, ap.decision, rc.result_json FROM action ac LEFT JOIN approval ap ON ap.action_id=ac.id
                          LEFT JOIN receipt rc ON rc.action_id=ac.id WHERE ac.run_id=?""", run_id):
        actions[a["step_key"]] = {"args_digest": a["args_digest"], "decision": a["decision"]}
        if a["result_json"]:
            receipts[a["step_key"]] = {"args_digest": a["args_digest"], "result_json": a["result_json"]}
    if tamper:
        tamper(calls, tools)
    ver = store.one("SELECT * FROM workflow_version WHERE id=?", run["version_id"])
    original_steps = {(s["node_id"], s["iter"]): s["output_digest"]
                      for s in store.all("SELECT * FROM step WHERE run_id=? AND status='SUCCEEDED'", run_id)}
    t0 = run["created_at"]
    tick = [0]

    def clock() -> float:
        tick[0] += 1
        return t0 + tick[0] / 1000

    with tempfile.TemporaryDirectory(prefix="af-replay-") as tmp:
        scratch = Store(tmp)
        ws, uid, _ = scratch.bootstrap("replay", "replayer")
        vid, _ = scratch.publish_version(ws, uid, json.loads(ver["canonical_json"]), json.loads(ver["ir_json"]), ver["sha256"])
        inputs = json.loads(run["inputs_json"])
        engine = Engine(scratch, RecordedModel(calls), clock=clock, replay_of=run_id,
                        recording={"tools": tools, "actions": actions, "receipts": receipts})
        rid = engine.start_run(ws, vid, {"goal": inputs["goal"], "notes": inputs["notes"]}, uid, "recorded",
                               notes_meta=inputs["notes_meta"], mode="replay", parent_run_id=run_id)
        state = engine.run(rid)
        replay_steps = {(s["node_id"], s["iter"]): (s["output_digest"], s["status"], s["error_code"], s["error"])
                        for s in scratch.all("SELECT * FROM step WHERE run_id=?", rid)}
        ir = json.loads(ver["ir_json"])
        divergence = None
        for (node, it), expected in sorted(original_steps.items(), key=lambda kv: (ir["order"].index(kv[0][0]), kv[0][1])):
            got = replay_steps.get((node, it))
            actual = got[0] if got else None
            if actual != expected:
                divergence = {"step": f"{node}/{it}" if it else node, "expected": expected,
                              "actual": actual, "status": got[1] if got else "missing",
                              "error": f"{got[2]}: {got[3]}" if got and got[2] else None}
                break
        written = scratch.all("SELECT * FROM receipt")
        events = scratch.one("SELECT seq FROM run WHERE id=?", rid)["seq"]
        scratch.close()
    return {"run": run_id, "replay_state": state, "steps_compared": len(original_steps),
            "match": divergence is None and state == "SUCCEEDED", "first_divergence": divergence,
            "model_calls_used": len(calls), "effects_written": len(written), "events": events,
            "compiler": ir["compiler"]}


# ----- evaluation -------------------------------------------------------------------------------
def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return (0.0, 0.0)
    p = k / n
    den = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / den
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / den
    return (max(0.0, centre - half), min(1.0, centre + half))


def _score(store: Store, ws: str, case: dict, run_id: str) -> dict[str, Any]:
    run = store.one("SELECT * FROM run WHERE id=?", run_id)
    out: dict[str, Any] = {"state": run["state"], "error": run["error_code"], "tokens": run["used_tokens"],
                           "steps": run["used_steps"]}
    if run["state"] != "SUCCEEDED":
        out.update(success=False, unsupported=0, claims=0)
        return out
    end = store.one("SELECT output_json FROM step WHERE run_id=? AND node_id='end'", run_id)
    report = json.loads(end["output_json"])["result"]
    inputs = json.loads(run["inputs_json"])
    passages = {}
    for aid in inputs["notes"]:
        for p in split_passages(aid, store.read_artifact(ws, aid).decode()):
            passages[p["id"]] = p["text"].lower()
    claims = [c for s in report["sections"] for c in s["claims"]]
    text = " ".join(c["text"].lower() for c in claims)
    unsupported = 0
    for c in claims:
        words = [w for w in c["text"].lower().split() if len(w) > 3]
        cited = " ".join(passages.get(e, "") for e in c["evidence"])
        if not words or sum(w in cited for w in words) / len(words) < 0.5:
            unsupported += 1
    hit = all(e in text for e in case.get("expect", []))
    clean = not any(bad in text for bad in case.get("must_not_contain", []))
    out.update(success=hit and clean and unsupported == 0, unsupported=unsupported, claims=len(claims))
    return out


def evaluate(store: Store, ws: str, user: str, model_name: str = "scripted", seed: int = 11) -> dict[str, Any]:
    corpus = json.loads(resources.files("agentfoundry").joinpath("fixtures/eval/cases.json").read_text())
    variants = {"single-agent": "eval_single", "planner-worker-reviewer": "eval_team"}
    vids = {v: publish_workflow(store, ws, user, template_text(t))[0] for v, t in variants.items()}
    model = make_model(model_name)
    rows: dict[str, list[dict]] = {v: [] for v in variants}
    for case in corpus["cases"]:
        ids = import_notes(store, ws, sorted(case["notes"].items()))
        for v, vid in vids.items():
            engine = Engine(store, model)
            t0 = time.monotonic()
            rid = engine.start_run(ws, vid, {"goal": case["goal"], "notes": ids}, user, model_name)
            engine.run(rid)
            r = _score(store, ws, case, rid)
            r.update(case=case["id"], category=case["category"], run=rid, ms=int((time.monotonic() - t0) * 1000))
            rows[v].append(r)
    summary = {}
    for v, rs in rows.items():
        k = sum(r["success"] for r in rs)
        lat = sorted(r["ms"] for r in rs)
        summary[v] = {"success": k, "n": len(rs), "rate": k / len(rs), "wilson95": wilson(k, len(rs)),
                      "invalid_runs": sum(r["state"] != "SUCCEEDED" for r in rs),
                      "unsupported_claims": sum(r["unsupported"] for r in rs),
                      "tokens": sum(r["tokens"] for r in rs), "steps": sum(r["steps"] for r in rs),
                      "p50_ms": lat[len(lat) // 2], "p95_ms": lat[min(len(lat) - 1, int(len(lat) * 0.95))]}
    a, b = rows["planner-worker-reviewer"], rows["single-agent"]
    diffs = [int(x["success"]) - int(y["success"]) for x, y in zip(a, b, strict=True)]
    rng = random.Random(seed)
    boots = sorted(sum(rng.choice(diffs) for _ in diffs) / len(diffs) for _ in range(2000))
    ci = (boots[50], boots[1949])
    mean = sum(diffs) / len(diffs)
    verdict = ("no superiority claim: the interval includes zero" if ci[0] <= 0 <= ci[1]
               else "difference excludes zero on this small corpus; treat as a hypothesis, not a result")
    return {"corpus": corpus["version"], "model": model_name, "cases": len(corpus["cases"]), "variants": summary,
            "paired_difference": {"mean": mean, "bootstrap95": ci, "verdict": verdict}, "rows": rows}


# ----- memory, observability, versions ----------------------------------------------------------
def remember_run(store: Store, ws: str, user: str, run_id: str, ttl_days: int | None = None) -> list[str]:
    """Save a succeeded run's report sections to workspace memory, each citing the run."""
    run = store.one("SELECT * FROM run WHERE id=? AND workspace_id=?", run_id, ws)
    if run is None:
        raise KeyError("no such run in this workspace")
    if run["state"] != "SUCCEEDED":
        raise ValueError("only succeeded runs can be remembered")
    report = None
    for row in store.all("SELECT output_json FROM step WHERE run_id=? AND status='SUCCEEDED'", run_id):
        out = json.loads(row["output_json"])
        if isinstance(out.get("report"), dict):
            report = out["report"]
    if report is None:
        raise ValueError("this run produced no report")
    ids = []
    for sec in report["sections"]:
        content = " ".join(c["text"] for c in sec["claims"])[:4000]
        ids.append(store.memory_save(ws, user, f"{sec['heading']} ({report['title']})"[:120], content,
                                     f"run:{run_id}", run_id=run_id, ttl_days=ttl_days))
    return ids


def list_runs(store: Store, ws: str, limit: int = 50) -> list[dict[str, Any]]:
    rows = store.all("""SELECT r.id, r.state, r.mode, r.parent_run_id, r.fork_node, r.used_steps, r.used_tokens,
                        r.active_ms, r.error_code, r.created_at, r.inputs_json, w.name AS workflow
                        FROM run r JOIN workflow_version v ON v.id=r.version_id JOIN workflow w ON w.id=v.workflow_id
                        WHERE r.workspace_id=? ORDER BY r.created_at DESC, r.id LIMIT ?""", ws, limit)
    return [{k: r[k] for k in r.keys() if k != "inputs_json"} | {"goal": json.loads(r["inputs_json"])["goal"]}  # noqa: SIM118 (sqlite3.Row iterates values)
            for r in rows]


def trace(store: Store, run_id: str) -> list[dict[str, Any]]:
    """Spans per step attempt from the journal: claimed -> succeeded/failed/waiting."""
    spans: dict[str, dict[str, Any]] = {}
    for e in store.events(run_id):
        node = e["node"]
        if not node:
            continue
        if e["kind"] == "step.claimed":
            spans[node] = {"step": node, "start": e["ts"], "end": None, "status": "running",
                           "attempt": json.loads(e["payload_json"]).get("attempt")}
        elif e["kind"] in ("step.succeeded", "step.failed", "approval.requested", "step.retry") and node in spans:
            spans[node]["end"] = e["ts"]
            spans[node]["status"] = {"step.succeeded": "ok", "step.failed": "error", "step.retry": "retry",
                                     "approval.requested": "waiting"}[e["kind"]]
        elif e["kind"] in ("step.skipped", "step.copied"):
            spans[node] = {"step": node, "start": e["ts"], "end": e["ts"], "attempt": 0,
                           "status": "skipped" if e["kind"] == "step.skipped" else "copied"}
    out = sorted(spans.values(), key=lambda s: (s["start"], s["step"]))
    for s in out:
        s["ms"] = int(((s["end"] or s["start"]) - s["start"]) * 1000)
    return out


def metrics(store: Store) -> str:
    """Prometheus text exposition. Counts only: no goals, no note text, no identities."""
    lines = ["# HELP agentfoundry_runs Runs by state.", "# TYPE agentfoundry_runs gauge"]
    for r in store.all("SELECT state, COUNT(*) AS n FROM run GROUP BY state ORDER BY state"):
        lines.append(f'agentfoundry_runs{{state="{r["state"]}"}} {r["n"]}')
    lines += ["# HELP agentfoundry_steps Steps by status.", "# TYPE agentfoundry_steps gauge"]
    for r in store.all("SELECT status, COUNT(*) AS n FROM step GROUP BY status ORDER BY status"):
        lines.append(f'agentfoundry_steps{{status="{r["status"]}"}} {r["n"]}')
    lines += ["# HELP agentfoundry_tool_calls_total Tool calls by decision.", "# TYPE agentfoundry_tool_calls_total counter"]
    for r in store.all("SELECT tool_id, decision, COUNT(*) AS n FROM tool_call GROUP BY tool_id, decision "
                       "ORDER BY tool_id, decision"):
        lines.append(f'agentfoundry_tool_calls_total{{tool="{r["tool_id"][:40]}",decision="{r["decision"]}"}} {r["n"]}')
    tok = store.one("SELECT COALESCE(SUM(used_tokens),0) AS t, COALESCE(SUM(used_steps),0) AS s FROM run")
    lines += ["# TYPE agentfoundry_tokens_total counter", f"agentfoundry_tokens_total {tok['t']}",
              "# TYPE agentfoundry_steps_total counter", f"agentfoundry_steps_total {tok['s']}"]
    pend = store.one("SELECT COUNT(*) AS n FROM approval WHERE decision IS NULL")["n"]
    lines += ["# TYPE agentfoundry_approvals_pending gauge", f"agentfoundry_approvals_pending {pend}"]
    mem = store.one("SELECT COUNT(*) AS n FROM memory_item WHERE deleted_at IS NULL")["n"]
    lines += ["# TYPE agentfoundry_memory_items gauge", f"agentfoundry_memory_items {mem}"]
    return "\n".join(lines) + "\n"


def version_diff(store: Store, ws: str, a: str, b: str) -> dict[str, Any]:
    """Structural diff of two compiled versions: nodes added, removed and changed."""
    va, vb = store.version(ws, a), store.version(ws, b)
    if va is None or vb is None:
        raise KeyError("both versions must exist in this workspace")
    ia, ib = json.loads(va["ir_json"]), json.loads(vb["ir_json"])
    na, nb = ia["nodes"], ib["nodes"]
    changed = []
    for nid in sorted(set(na) & set(nb)):
        fields = [f for f in ("kind", "config", "inputs", "preds", "when") if na[nid].get(f) != nb[nid].get(f)]
        if fields:
            changed.append({"node": nid, "fields": fields})
    return {"from": a, "to": b, "added": sorted(set(nb) - set(na)), "removed": sorted(set(na) - set(nb)),
            "changed": changed, "limits": {k: [ia["limits"].get(k), ib["limits"].get(k)]
                                           for k in sorted(set(ia["limits"]) | set(ib["limits"]))
                                           if ia["limits"].get(k) != ib["limits"].get(k)},
            "same_digest": ia["digest"] == ib["digest"]}
