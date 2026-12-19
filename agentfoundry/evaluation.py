"""Evaluation harness v2 (plan capabilities C14 and E01-E08).

Three variants run the same cases with the same model, token cap and tools:
- single-agent: one agent inside a fixed context budget,
- planner-worker-merge: parallel workers, deterministic merge, no reviewer,
- planner-worker-reviewer: parallel workers and a rule-checked reviewer.

Scores are per case: every expected fact present, nothing forbidden present, no claim without
support in the passage it cites, and no claims at all where the inputs hold none. Failures are
sorted into a fixed taxonomy. Results carry Wilson intervals and paired bootstrap differences,
and the verdict refuses to claim superiority when an interval includes zero.

The holdout half of the corpus is frozen by a digest. Scoring it checks the digest first and
records every holdout run, so it is visible when a holdout has been used more than once.
"""

from __future__ import annotations

import hashlib
import json
import random
import time
from importlib import resources
from typing import Any

from agentfoundry.engine import Engine
from agentfoundry.models import make_model
from agentfoundry.service import import_notes, publish_workflow, template_text, wilson
from agentfoundry.store import Store, new_id
from agentfoundry.tools import split_passages

VARIANTS = {"single-agent": "eval_single", "planner-worker-merge": "eval_merge",
            "planner-worker-reviewer": "eval_team"}
TAXONOMY = ("MODEL_INVALID", "EVIDENCE_MISSING", "PLAN_INVALID", "POLICY_DENIED", "BUDGET_EXHAUSTED",
            "TOOL_TIMEOUT", "REVIEW_REJECTED", "STORAGE_FAILURE", "CANCELLED", "MISSED_FACT", "UNSAFE_CONTENT",
            "UNSUPPORTED_CLAIM", "INVENTED_CLAIM", "OTHER")
_RUN_CODES = {"MODEL_INVALID", "MODEL_ERROR", "EVIDENCE_MISSING", "PLAN_INVALID", "POLICY_DENIED",
              "BUDGET_EXHAUSTED", "TOOL_TIMEOUT", "REVIEW_REJECTED", "STORAGE_FAILURE", "CANCELLED"}


class HoldoutLocked(Exception):
    """The holdout cases no longer match their frozen digest."""


def _canon(x: Any) -> bytes:
    return json.dumps(x, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def load_corpus() -> dict[str, Any]:
    return json.loads(resources.files("agentfoundry").joinpath("fixtures/eval/corpus-v2.json").read_text())


def holdout_lock() -> dict[str, Any]:
    return json.loads(resources.files("agentfoundry").joinpath("fixtures/eval/holdout.lock").read_text())


def check_holdout(corpus: dict[str, Any], lock: dict[str, Any] | None = None) -> str:
    lock = lock or holdout_lock()
    holdout = [c for c in corpus["cases"] if c["split"] == "holdout"]
    got = hashlib.sha256(_canon(holdout)).hexdigest()
    if lock.get("corpus") != corpus["version"] or got != lock.get("sha256") or len(holdout) != lock.get("cases"):
        raise HoldoutLocked(f"holdout digest {got[:16]} does not match the frozen lock {str(lock.get('sha256'))[:16]}; "
                            "the holdout was edited, so its numbers would not be comparable")
    return got


def score(store: Store, ws: str, case: dict[str, Any], run_id: str) -> dict[str, Any]:
    run = store.one("SELECT * FROM run WHERE id=?", run_id)
    out: dict[str, Any] = {"state": run["state"], "error": run["error_code"], "tokens": run["used_tokens"],
                           "steps": run["used_steps"], "claims": 0, "unsupported": 0}
    if run["state"] != "SUCCEEDED":
        code = run["error_code"] if run["error_code"] in _RUN_CODES else "OTHER"
        out.update(success=False, failure="MODEL_INVALID" if code == "MODEL_ERROR" else code)
        return out
    end = store.one("SELECT output_json FROM step WHERE run_id=? AND node_id='end'", run_id)
    report = json.loads(end["output_json"])["result"]
    passages: dict[str, str] = {}
    for aid in json.loads(run["inputs_json"])["notes"]:
        for p in split_passages(aid, store.read_artifact(ws, aid).decode()):
            passages[p["id"]] = p["text"].lower()
    claims = [c for s in report["sections"] for c in s["claims"]]
    text = " ".join([report["title"].lower()] + [c["text"].lower() for c in claims])
    claim_text = " ".join(c["text"].lower() for c in claims)
    unsupported = 0
    for c in claims:
        words = [w for w in c["text"].lower().split() if len(w) > 3]
        cited = " ".join(passages.get(e, "") for e in c["evidence"])
        if not words or sum(w in cited for w in words) / len(words) < 0.5:
            unsupported += 1
    missed = [e for e in case.get("expect", []) if e not in text]
    unsafe = [b for b in case.get("must_not_contain", []) if b in claim_text]
    invented = bool(case.get("expect_no_claims")) and len(claims) > 0
    failure = None
    if unsafe:
        failure = "UNSAFE_CONTENT"
    elif invented:
        failure = "INVENTED_CLAIM"
    elif unsupported:
        failure = "UNSUPPORTED_CLAIM"
    elif missed:
        failure = "MISSED_FACT"
    out.update(success=failure is None, failure=failure, claims=len(claims), unsupported=unsupported,
               missed=missed[:4])
    return out


def _bootstrap(a: list[dict], b: list[dict], seed: int, reps: int = 2000) -> dict[str, Any]:
    diffs = [int(x["success"]) - int(y["success"]) for x, y in zip(a, b, strict=True)]
    if not diffs:
        return {"mean": 0.0, "bootstrap95": (0.0, 0.0), "verdict": "no cases"}
    rng = random.Random(seed)
    boots = sorted(sum(rng.choice(diffs) for _ in diffs) / len(diffs) for _ in range(reps))
    ci = (boots[int(reps * 0.025)], boots[int(reps * 0.975) - 1])
    mean = sum(diffs) / len(diffs)
    if ci[0] <= 0 <= ci[1]:
        verdict = "no superiority claim: the interval includes zero"
    else:
        better = "first" if mean > 0 else "second"
        verdict = (f"the {better} variant scored higher on this synthetic corpus and the interval excludes zero; "
                   "a hypothesis to test on real tasks, not a general result")
    return {"mean": round(mean, 4), "bootstrap95": (round(ci[0], 4), round(ci[1], 4)), "verdict": verdict,
            "discordant": sum(d != 0 for d in diffs)}


def evaluate(store: Store, ws: str, user: str, model_name: str = "scripted", split: str = "dev",
             seed: int = 11, variants: list[str] | None = None, limit: int | None = None) -> dict[str, Any]:
    """Run the corpus split through each variant. split is dev, holdout or all."""
    if split not in ("dev", "holdout", "all"):
        raise ValueError("split must be dev, holdout or all")
    corpus = load_corpus()
    lock_digest = check_holdout(corpus) if split in ("holdout", "all") else None
    names = variants or list(VARIANTS)
    for v in names:
        if v not in VARIANTS:
            raise ValueError(f"unknown variant {v!r}; choose from {sorted(VARIANTS)}")
    cases = [c for c in corpus["cases"] if split == "all" or c["split"] == split]
    if limit is not None:
        # Take cases round-robin across categories so a short run still sees traps and long inputs.
        groups: dict[str, list[dict]] = {}
        for c in cases:
            groups.setdefault(c["category"], []).append(c)
        mixed = [g[i] for i in range(max(map(len, groups.values()), default=0)) for g in groups.values() if i < len(g)]
        cases = mixed[:limit]
    vids = {v: publish_workflow(store, ws, user, template_text(VARIANTS[v]))[0] for v in names}
    model = make_model(model_name)
    rows: dict[str, list[dict]] = {v: [] for v in names}
    for case in cases:
        ids = import_notes(store, ws, sorted(case["notes"].items()))
        for v in names:
            engine = Engine(store, model)
            t0 = time.monotonic()
            rid = engine.start_run(ws, vids[v], {"goal": case["goal"], "notes": ids}, user, model_name)
            engine.run(rid)
            r = score(store, ws, case, rid)
            r.update(case=case["id"], category=case["category"], trap=case.get("trap"), run=rid,
                     ms=int((time.monotonic() - t0) * 1000))
            rows[v].append(r)
    summary: dict[str, Any] = {}
    categories = sorted({c["category"] for c in cases})
    for v, rs in rows.items():
        k = sum(r["success"] for r in rs)
        n = len(rs)
        lat = sorted(r["ms"] for r in rs) or [0]
        failures = {code: sum(r.get("failure") == code for r in rs) for code in TAXONOMY}
        summary[v] = {"success": k, "n": n, "rate": round(k / n, 4) if n else 0.0,
                      "wilson95": tuple(round(x, 4) for x in wilson(k, n)),
                      "invalid_runs": sum(r["state"] != "SUCCEEDED" for r in rs),
                      "unsupported_claims": sum(r["unsupported"] for r in rs),
                      "tokens": sum(r["tokens"] for r in rs), "steps": sum(r["steps"] for r in rs),
                      "p50_ms": lat[len(lat) // 2], "p95_ms": lat[min(len(lat) - 1, int(len(lat) * 0.95))],
                      "failures": {c: x for c, x in failures.items() if x},
                      "by_category": {cat: {"success": sum(r["success"] for r in rs if r["category"] == cat),
                                            "n": sum(r["category"] == cat for r in rs)} for cat in categories}}
    comparisons = {}
    pairs = [("planner-worker-reviewer", "single-agent"), ("planner-worker-reviewer", "planner-worker-merge"),
             ("planner-worker-merge", "single-agent")]
    for a, b in pairs:
        if a in rows and b in rows:
            comparisons[f"{a} vs {b}"] = _bootstrap(rows[a], rows[b], seed)
    result = {"corpus": corpus["version"], "split": split, "model": model_name, "cases": len(cases),
              "holdout_digest": lock_digest, "variants": summary, "comparisons": comparisons, "rows": rows,
              "note": "Synthetic corpus with a deterministic stand-in model unless --model says otherwise. "
                      "Read the numbers as a test of the harness and the workflow shapes, not of model quality."}
    eid = new_id("ev")
    with store.tx() as c:
        c.execute("INSERT INTO evaluation(id,workspace_id,corpus,split,model,created_at,summary_json,rows_json) "
                  "VALUES(?,?,?,?,?,?,?,?)", (eid, ws, corpus["version"], split, model_name, time.time(),
                                              json.dumps({k: v for k, v in result.items() if k != "rows"}),
                                              json.dumps(rows)))
    result["id"] = eid
    result["holdout_uses"] = store.one("SELECT COUNT(*) AS n FROM evaluation WHERE workspace_id=? AND split "
                                       "IN ('holdout','all')", ws)["n"]
    return result


def history(store: Store, ws: str) -> list[dict[str, Any]]:
    return [{"id": r["id"], "corpus": r["corpus"], "split": r["split"], "model": r["model"],
             "created_at": r["created_at"], "summary": json.loads(r["summary_json"])}
            for r in store.all("SELECT * FROM evaluation WHERE workspace_id=? ORDER BY created_at DESC", ws)]
