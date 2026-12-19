"""Evidence bundles, backup/restore, retention, and the v2 evaluation harness."""
import copy
import io
import json
import zipfile

import pytest

from agentfoundry import evaluation, portability, service
from agentfoundry.store import Store


def finished(env):
    vid = service.publish_workflow(env.store, env.ws, env.uid, service.template_text("issue_triage"))[0]
    notes = service.import_notes(env.store, env.ws, service.fixture_set("issues"))[3:]
    eng = env.engine()
    rid = eng.start_run(env.ws, vid, {"goal": "Triage the docs typo", "notes": notes}, env.uid, "scripted")
    assert eng.run(rid) == "SUCCEEDED"
    return rid


def rewrite(data, name, fn):
    src = zipfile.ZipFile(io.BytesIO(data))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for n in src.namelist():
            body = src.read(n)
            z.writestr(n, fn(body) if n == name else body)
    return out.getvalue()


def test_bundle_verifies_offline(env):
    rid = finished(env)
    data = portability.export_run(env.store, env.ws, rid)
    v = portability.verify_bundle(data)
    assert v["ok"] and v["run"] == rid and v["problems"] == []
    names = zipfile.ZipFile(io.BytesIO(data)).namelist()
    assert {"manifest.json", "events.jsonl", "run.json"} <= set(names)


def test_bundle_is_deterministic(env):
    rid = finished(env)
    a = portability.export_run(env.store, env.ws, rid)
    b = portability.export_run(env.store, env.ws, rid)
    assert portability.verify_bundle(a) == portability.verify_bundle(b)


def test_bundle_detects_a_changed_file(env):
    rid = finished(env)
    bad = rewrite(portability.export_run(env.store, env.ws, rid), "run.json", lambda b: b.replace(b"SUCCEEDED", b"FAILED"))
    v = portability.verify_bundle(bad)
    assert not v["ok"] and any("changed" in p for p in v["problems"])


def test_bundle_detects_a_forged_event(env):
    rid = finished(env)

    def forge(body):
        lines = body.decode().splitlines()
        e = json.loads(lines[2])
        e["actor"] = "mallory"
        lines[2] = json.dumps(e, sort_keys=True)
        return ("\n".join(lines) + "\n").encode()
    bad = rewrite(portability.export_run(env.store, env.ws, rid), "events.jsonl", forge)
    assert not portability.verify_bundle(bad)["ok"]


def test_bundle_without_manifest(env):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("run.json", "{}")
    assert portability.verify_bundle(out.getvalue()) == {"ok": False, "problems": ["manifest.json is missing"]}


def test_export_refuses_other_workspaces(env):
    rid = finished(env)
    ws2 = env.store.create_workspace("lab", env.uid)
    with pytest.raises(KeyError):
        portability.export_run(env.store, ws2, rid)


def test_backup_and_restore_roundtrip(env, tmp_path):
    rid = finished(env)
    b = portability.backup(env.store, tmp_path / "bk")
    assert b["files"] > 1 and b["schema_version"] == 2
    r = portability.restore(tmp_path / "bk", tmp_path / "restored")
    assert r["chains_ok"] and r["runs"] >= 1
    s2 = Store(tmp_path / "restored")
    assert s2.one("SELECT state FROM run WHERE id=?", rid)["state"] == "SUCCEEDED"
    assert s2.verify_chain(rid)[0]
    s2.close()


def test_backup_never_overwrites(env, tmp_path):
    (tmp_path / "bk").mkdir()
    (tmp_path / "bk" / "x").write_text("keep")
    with pytest.raises(FileExistsError):
        portability.backup(env.store, tmp_path / "bk")


def test_restore_refuses_changed_backup_and_full_home(env, tmp_path):
    finished(env)
    portability.backup(env.store, tmp_path / "bk")
    with pytest.raises(FileExistsError):
        portability.restore(tmp_path / "bk", env.home)
    db = tmp_path / "bk" / "agentfoundry.db"
    db.write_bytes(db.read_bytes() + b"x")
    with pytest.raises(ValueError, match="missing or changed"):
        portability.restore(tmp_path / "bk", tmp_path / "new")


def test_restore_rejects_non_backups(tmp_path):
    (tmp_path / "x").mkdir()
    (tmp_path / "x" / "backup.json").write_text(json.dumps({"format": "other"}))
    with pytest.raises(ValueError):
        portability.restore(tmp_path / "x", tmp_path / "new")


def test_retention_dry_run_then_apply_keeps_in_use(env):
    import time
    vid = env.vid
    eng = env.engine()
    rid = eng.start_run(env.ws, vid, {"goal": "Summarise the pilot", "notes": env.ids}, env.uid, "scripted")
    eng.run(rid)   # waiting for approval: inputs in use
    later = time.time() + 400 * 86400
    plan = portability.apply_retention(env.store, env.ws, 30, env.uid, now=later, dry_run=True)
    assert set(env.ids) <= set(plan["kept_in_use"])
    assert not set(env.ids) & set(plan["would_remove"])
    extra = service.import_notes(env.store, env.ws, [("old.md", "# Old\nstale note text")])
    done = portability.apply_retention(env.store, env.ws, 30, env.uid, now=later)
    assert extra[0] in done["removed"]
    assert env.store.artifact(env.ws, env.ids[0]) is not None


def test_eval_dev_split_is_balanced_and_reproducible(env):
    a = evaluation.evaluate(env.store, env.ws, env.uid, "scripted", "dev", limit=6)
    b = evaluation.evaluate(env.store, env.ws, env.uid, "scripted", "dev", limit=6)
    for v in a["variants"]:
        assert a["variants"][v]["success"] == b["variants"][v]["success"]
    cats = {r["category"] for r in a["rows"]["single-agent"]}
    assert len(cats) > 1          # round-robin over categories, not the first few plain cases
    assert a["holdout_digest"] is None


def test_eval_summary_shape(env):
    r = evaluation.evaluate(env.store, env.ws, env.uid, "scripted", "dev", limit=4,
                            variants=["single-agent", "planner-worker-merge"])
    s = r["variants"]["single-agent"]
    lo, hi = s["wilson95"]
    assert 0 <= lo <= s["rate"] <= hi <= 1
    assert s["n"] == 4 and set(s["by_category"])
    comp = r["comparisons"]["planner-worker-merge vs single-agent"]
    assert {"mean", "bootstrap95", "verdict"} <= set(comp)


def test_eval_rejects_bad_split_and_variant(env):
    with pytest.raises(ValueError):
        evaluation.evaluate(env.store, env.ws, env.uid, "scripted", "train")
    with pytest.raises(ValueError):
        evaluation.evaluate(env.store, env.ws, env.uid, "scripted", "dev", variants=["oracle"])


def test_holdout_lock_matches_shipped_corpus():
    c = evaluation.load_corpus()
    assert len(evaluation.check_holdout(c)) == 64
    assert {x["split"] for x in c["cases"]} == {"dev", "holdout"}


def test_edited_holdout_is_refused():
    c = copy.deepcopy(evaluation.load_corpus())
    for case in c["cases"]:
        if case["split"] == "holdout":
            case["goal"] += " (edited)"
            break
    with pytest.raises(evaluation.HoldoutLocked):
        evaluation.check_holdout(c)


def test_corpus_has_traps_and_unique_ids():
    c = evaluation.load_corpus()
    ids = [x["id"] for x in c["cases"]]
    assert len(ids) == len(set(ids)) == 60
    assert any(x.get("trap") for x in c["cases"])


def test_eval_history_lists_runs(env):
    evaluation.evaluate(env.store, env.ws, env.uid, "scripted", "dev", limit=2, variants=["single-agent"])
    assert evaluation.history(env.store, env.ws)


def test_wilson_edges():
    assert evaluation.wilson(0, 0) == (0.0, 0.0) or evaluation.wilson(0, 0)[0] == 0
    lo, hi = evaluation.wilson(10, 10)
    assert hi == pytest.approx(1.0) and lo < 1
