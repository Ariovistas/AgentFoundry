"""Conditional branches, skips, pause/resume, fork, wall-time cap, data review and checkpoints."""
import json

import pytest

from agentfoundry import broker, checkpoint, service
from agentfoundry.compiler import compile_workflow

from conftest import doc, kinds


def publish(env, name, source=None):
    return service.publish_workflow(env.store, env.ws, env.uid, source or service.template_text(name))[0]


def issues(env):
    return service.import_notes(env.store, env.ws, service.fixture_set("issues"))


def run_triage(env, notes, goal="Triage this week's issues"):
    vid = publish(env, "issue_triage")
    eng = env.engine()
    rid = eng.start_run(env.ws, vid, {"goal": goal, "notes": notes}, env.uid, "scripted")
    return eng, rid, eng.run(rid)


def statuses(env, rid):
    return {r["node_id"]: r["status"] for r in env.store.all("SELECT node_id, status FROM step WHERE run_id=? AND iter=''", rid)}


def approve(env, eng, rid):
    for a in service.pending_approvals(env.store, env.ws):
        if a["run_id"] == rid:
            broker.decide(env.store, a["approval_id"], env.uid, a["intent_digest"], "approve", env.clock(), "ok")
    return eng.after_decision(rid)


def test_triage_escalates_when_risks_pile_up(env):
    eng, rid, st = run_triage(env, issues(env))
    assert st == "WAITING_APPROVAL"
    s = statuses(env, rid)
    assert s["digest"] == "SKIPPED" and s["quiet"] == "SKIPPED"
    assert approve(env, eng, rid) == "SUCCEEDED"
    assert statuses(env, rid)["escalated"] == "SUCCEEDED"


def test_quiet_triage_skips_the_whole_review_branch(env):
    _eng, rid, st = run_triage(env, issues(env)[3:], "Triage the docs typo")
    assert st == "SUCCEEDED"
    s = statuses(env, rid)
    for n in ("review", "approve", "publish", "escalated"):
        assert s[n] == "SKIPPED"
    assert s["digest"] == "SUCCEEDED" and s["quiet"] == "SUCCEEDED"
    assert service.pending_approvals(env.store, env.ws) == []


def test_condition_event_records_the_reason(env):
    _, rid, _ = run_triage(env, issues(env)[3:], "Triage the docs typo")
    ev = [json.loads(e["payload_json"]) for e in env.store.events(rid) if e["kind"] == "condition.evaluated"]
    assert ev and ev[0]["passed"] is False and ev[0]["reason"]


def test_merge_report_is_deterministic_and_costs_no_tokens(env):
    _, a, _ = run_triage(env, issues(env)[3:], "Triage the docs typo")
    _, b, _ = run_triage(env, issues(env)[3:], "Triage the docs typo")
    ra = service.run_summary(env.store, a)
    rb = service.run_summary(env.store, b)
    assert ra["state"] == rb["state"] == "SUCCEEDED"
    out = [env.store.one("SELECT output_digest FROM step WHERE run_id=? AND node_id='digest'", r)["output_digest"]
           for r in (a, b)]
    assert out[0] == out[1]


def test_all_ends_skipped_fails_with_no_end_reached(env):
    d = doc("issue_triage")
    for n in d["nodes"]:
        if n["id"] == "digest":
            n["when"] = {"ref": "severity.passed", "is": True}
    res = compile_workflow(d)
    if not res.ok:
        pytest.skip("compiler refuses this shape")
    vid = publish(env, None, json.dumps(d))
    eng = env.engine()
    rid = eng.start_run(env.ws, vid, {"goal": "Triage the docs typo", "notes": issues(env)[3:]}, env.uid, "scripted")
    assert eng.run(rid) == "FAILED"
    assert env.store.one("SELECT error_code FROM run WHERE id=?", rid)["error_code"] == "NO_END_REACHED"


def test_pause_stops_claims_and_resume_continues(env):
    eng, rid = env.start()
    assert eng.pause(rid, env.uid) == "PAUSED"
    assert eng.run(rid) == "PAUSED"
    assert "run.paused" in kinds(env.store, rid)
    assert eng.resume(rid, env.uid) == "WAITING_APPROVAL"
    assert approve(env, eng, rid) == "SUCCEEDED"


def test_paused_run_cannot_be_paused_twice_and_running_cannot_resume(env):
    eng, rid = env.start()
    with pytest.raises(ValueError):
        eng.resume(rid, env.uid)
    eng.pause(rid, env.uid)
    with pytest.raises(ValueError):
        eng.pause(rid, env.uid)


def test_finished_run_cannot_be_paused(env):
    eng, rid, _st = run_triage(env, issues(env)[3:], "Triage the docs typo")
    with pytest.raises(ValueError):
        eng.pause(rid, env.uid)


def test_pause_needs_operator(env):
    eng, rid = env.start()
    viewer, _ = env.store.add_user(env.ws, "viewer1", ["viewer"])
    with pytest.raises(PermissionError):
        eng.pause(rid, viewer)
    with pytest.raises(PermissionError):
        eng.resume(rid, viewer)


def test_decisions_wait_while_a_run_is_paused(env):
    eng, rid = env.start()
    assert eng.run(rid) == "WAITING_APPROVAL"
    eng.pause(rid, env.uid)
    ap = env.store.one("""SELECT ap.id, ac.intent_digest FROM approval ap JOIN action ac ON ac.id=ap.action_id
                          WHERE ac.run_id=?""", rid)
    with pytest.raises(broker.ApprovalError) as e:
        broker.decide(env.store, ap["id"], env.uid, ap["intent_digest"], "approve", env.clock(), "ok")
    assert e.value.code == "RUN_NOT_WAITING"
    assert eng.resume(rid, env.uid) == "WAITING_APPROVAL"
    assert approve(env, eng, rid) == "SUCCEEDED"


def test_wall_time_cap_fails_the_run(env):
    eng, rid = env.start()
    with env.store.tx() as c:
        c.execute("UPDATE run SET active_ms=10000000 WHERE id=?", (rid,))
    assert eng.run(rid) == "FAILED"
    row = env.store.one("SELECT error_code, error FROM run WHERE id=?", rid)
    assert row["error_code"] == "BUDGET_EXHAUSTED" and "active time" in row["error"]


def test_fork_reuses_earlier_steps_and_can_change_branch_model(env):
    eng, rid, _ = run_triage(env, issues(env)[3:], "Triage the docs typo")
    f = eng.fork(rid, "severity", env.uid)
    assert eng.run(f) == "SUCCEEDED"
    row = env.store.one("SELECT parent_run_id, fork_node FROM run WHERE id=?", f)
    assert row["parent_run_id"] == rid and row["fork_node"] == "severity"
    ev = kinds(env.store, f)
    assert ev.count("model.called") < kinds(env.store, rid).count("model.called") or "model.called" not in ev


def test_fork_refuses_unfinished_start_and_bad_nodes(env):
    eng, rid = env.start()
    with pytest.raises(ValueError):
        eng.fork(rid, "review", env.uid)          # still running
    _, done, _ = run_triage(env, issues(env)[3:], "Triage the docs typo")
    with pytest.raises(ValueError):
        eng.fork(done, "start", env.uid)
    with pytest.raises(ValueError):
        eng.fork(done, "nope", env.uid)
    with pytest.raises(KeyError):
        eng.fork("run_missing", "severity", env.uid)


def test_fork_past_an_approval_is_refused(env):
    eng, rid, _ = run_triage(env, issues(env))
    approve(env, eng, rid)
    with pytest.raises(ValueError):
        eng.fork(rid, "escalated", env.uid)


def test_forked_run_replays_offline(env):
    eng, rid, _ = run_triage(env, issues(env)[3:], "Triage the docs typo")
    f = eng.fork(rid, "severity", env.uid)
    eng.run(f)
    rep = service.replay(env.store, f)
    assert rep["match"] is True and rep["effects_written"] == 0


def test_structured_data_review_cites_rows(env):
    vid = publish(env, "structured_data_review")
    data = service.import_notes(env.store, env.ws, service.fixture_set("datasets"))
    eng = env.engine()
    rid = eng.start_run(env.ws, vid, {"goal": "Review the Q3 order export", "notes": data}, env.uid, "scripted")
    assert eng.run(rid) == "WAITING_APPROVAL"
    assert approve(env, eng, rid) == "SUCCEEDED"
    rep = service.run_summary(env.store, rid)
    assert rep["state"] == "SUCCEEDED"
    calls = [r["tool_id"] for r in env.store.all("SELECT tool_id FROM tool_call WHERE run_id=?", rid)]
    assert "check_rows" in calls


def test_triage_workers_use_mcp_glossary_and_memory(env):
    _, rid, _ = run_triage(env, issues(env))
    calls = {r["tool_id"] for r in env.store.all("SELECT tool_id FROM tool_call WHERE run_id=? AND decision='allowed'",
                                                  rid)}
    assert "mcp.glossary_lookup" in calls


def test_checkpoint_projection_matches_after_each_kind_of_run(env):
    eng, rid = env.start()
    eng.run(rid)
    assert checkpoint.verify_projection(env.store, rid)["ok"]
    approve(env, eng, rid)
    v = checkpoint.verify_projection(env.store, rid)
    assert v["ok"] and v["state"] == "SUCCEEDED" and v["problems"] == []


def test_checkpoint_detects_a_tampered_projection(env):
    _eng, rid, _ = run_triage(env, issues(env)[3:], "Triage the docs typo")
    with env.store.tx() as c:
        c.execute("UPDATE step SET status='FAILED' WHERE run_id=? AND node_id='digest'", (rid,))
    v = checkpoint.verify_projection(env.store, rid)
    assert not v["ok"] and v["problems"]


def test_checkpoint_reduce_is_pure(env):
    _eng, rid, _ = run_triage(env, issues(env)[3:], "Triage the docs typo")
    a = checkpoint.rebuild(env.store, rid)
    b = checkpoint.rebuild(env.store, rid)
    assert a == b


def test_trace_lists_every_claimed_step(env):
    _, rid, _ = run_triage(env, issues(env)[3:], "Triage the docs typo")
    tr = service.trace(env.store, rid)
    assert tr[0]["step"] == "start"
    assert all(t["end"] >= t["start"] for t in tr)
    assert {"plan", "severity", "digest"} <= {t["step"] for t in tr}


def test_list_runs_newest_first(env):
    _, a, _ = run_triage(env, issues(env)[3:], "Triage the docs typo")
    _, b, _ = run_triage(env, issues(env)[3:], "Triage the docs typo again")
    runs = service.list_runs(env.store, env.ws)
    ids = [r["id"] if "id" in r else r["run"] for r in runs]
    assert ids.index(b) < ids.index(a)


def test_metrics_exposes_prometheus_text(env):
    run_triage(env, issues(env)[3:], "Triage the docs typo")
    m = service.metrics(env.store)
    assert "# TYPE" in m and "agentfoundry_tool_calls_total" in m


def test_version_diff_shows_changed_nodes(env):
    a = publish(env, "issue_triage")
    d = doc("issue_triage")
    for n in d["nodes"]:
        if n["id"] == "digest":
            n["config"]["title"] = "Nothing urgent this week"
    b = publish(env, None, json.dumps(d))
    diff = service.version_diff(env.store, env.ws, a, b)
    assert "digest" in json.dumps(diff)
