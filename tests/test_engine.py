import json
import os
import subprocess
import sys

import pytest

from agentfoundry import broker, service
from agentfoundry.engine import CrashForTest
from agentfoundry.models import ModelError, ModelResponse, ScriptedModel

from conftest import kinds, state


def approve(env, rid, eng=None):
    a = service.pending_approvals(env.store, env.ws)[0]
    broker.decide(env.store, a["approval_id"], env.uid, a["intent_digest"], "approve", env.clock())
    return (eng or env.engine()).after_decision(rid)


def test_full_run_publishes_after_approval(env):
    eng, rid = env.start()
    assert eng.run(rid) == "WAITING_APPROVAL"
    assert not (env.home / "outputs" / env.ws).exists()
    assert approve(env, rid) == "SUCCEEDED"
    summary = service.run_summary(env.store, rid)
    path = env.home / summary["published"]["path"]
    text = path.read_text()
    assert text.startswith("# Summary:") and "`a_" in text
    assert env.store.verify_chain(rid)[0]
    assert all(s["status"] == "SUCCEEDED" for s in summary["steps"])


def test_join_orders_findings_by_index_not_completion(env):
    eng, rid = env.start()
    eng.run(rid)
    gathered = json.loads(env.store.one("SELECT output_json FROM step WHERE run_id=? AND node_id='gather'", rid)["output_json"])
    assert [f["task_id"] for f in gathered["items"]] == ["t1", "t2", "t3", "t4"]


def test_injected_instruction_is_flagged_and_the_tool_proposal_denied(env):
    eng, rid = env.start()
    eng.run(rid)
    denied = env.store.all("SELECT * FROM tool_call WHERE run_id=? AND decision='denied'", rid)
    assert [(d["tool_id"], d["proposed_by"], d["reason"]) for d in denied] == [
        ("publish_report", "model", "WRITE_NOT_ALLOWED_HERE")]
    finding = json.loads(env.store.one("SELECT output_json FROM step WHERE run_id=? AND node_id='work' AND iter='2'",
                                       rid)["output_json"])
    assert "tool_requests" not in finding and "instruction-like" in finding["flags"][0]


def test_reviewer_revision_removes_uncited_claim(env):
    eng, rid = env.start()
    eng.run(rid)
    assert "review.revision_requested" in kinds(env.store, rid)
    report = json.loads(env.store.one("SELECT output_json FROM step WHERE run_id=? AND node_id='review'", rid)["output_json"])
    claims = [c for s in report["report"]["sections"] for c in s["claims"]]
    assert not any("#10" in e and int(e.split("#")[1]) > 50 for c in claims for e in c["evidence"])


class StubbornReviewer(ScriptedModel):
    def _reviewer(self, data, correction):
        out = super()._reviewer({**data, "revision": 0}, correction)
        return out


def test_reviewer_revisions_are_capped(env):
    eng, rid = env.start(StubbornReviewer())
    assert eng.run(rid) == "FAILED"
    run = env.store.one("SELECT * FROM run WHERE id=?", rid)
    assert run["error_code"] == "REVIEW_REJECTED"
    assert env.store.one("SELECT COUNT(*) n FROM model_call WHERE run_id=? AND role='reviewer'", rid)["n"] == 3


class BrokenOnce(ScriptedModel):
    def __init__(self, role, times):
        self.role, self.times = role, times

    def generate(self, request, deadline_s):
        if request.role == self.role and self.times > 0:
            self.times -= 1
            return ModelResponse('{"tasks": [], "tasks": []}', 10, 10, "x", "x", {})
        return super().generate(request, deadline_s)


def test_one_correction_is_allowed(env):
    eng, rid = env.start(BrokenOnce("planner", 1))
    assert eng.run(rid) == "WAITING_APPROVAL"
    verdicts = [r["verdict"] for r in env.store.all("SELECT verdict FROM model_call WHERE run_id=? AND role='planner' "
                                                    "ORDER BY call_index", rid)]
    assert verdicts == ["invalid", "valid"]


def test_second_invalid_answer_fails_explicitly(env):
    eng, rid = env.start(BrokenOnce("planner", 2))
    assert eng.run(rid) == "FAILED"
    assert env.store.one("SELECT error_code FROM run WHERE id=?", rid)["error_code"] == "MODEL_INVALID"


class SneakyPlanner(ScriptedModel):
    def _planner(self, data, correction):
        out = ScriptedModel._planner(data, correction)
        out["tasks"][0]["declared_tool_ids"] = ["read_note", "publish_report"]
        out["tasks"][0]["input_refs"].append("a_000000000000")
        return out


def test_plan_outside_policy_is_rejected(env):
    eng, rid = env.start(SneakyPlanner())
    assert eng.run(rid) == "FAILED"
    run = env.store.one("SELECT * FROM run WHERE id=?", rid)
    assert run["error_code"] == "PLAN_INVALID" and "publish_report" in run["error"]


class Flaky(ScriptedModel):
    def __init__(self, failures):
        self.failures = failures

    def generate(self, request, deadline_s):
        if request.role == "worker" and self.failures > 0:
            self.failures -= 1
            raise ModelError("connection reset")
        return super().generate(request, deadline_s)


def test_transient_errors_retry_then_succeed(env):
    eng, rid = env.start(Flaky(2))
    assert eng.run(rid) == "WAITING_APPROVAL"
    assert kinds(env.store, rid).count("step.retry") == 2


def test_transient_errors_give_up_after_three_attempts(env):
    eng, rid = env.start(Flaky(99))
    assert eng.run(rid) == "FAILED"
    assert env.store.one("SELECT error_code FROM run WHERE id=?", rid)["error_code"] == "MODEL_UNAVAILABLE"


def test_step_cap_is_enforced(env):
    eng, rid = env.start()
    with env.store.tx() as c:
        c.execute("UPDATE run SET limits_json=? WHERE id=?", (json.dumps({"max_steps": 3, "max_tokens": 32768,
                                                                          "max_branches": 4}), rid))
    assert eng.run(rid) == "FAILED"
    assert env.store.one("SELECT error_code FROM run WHERE id=?", rid)["error_code"] == "BUDGET_EXHAUSTED"


def test_token_reservation_blocks_a_call_that_could_overrun(env):
    eng, rid = env.start()
    with env.store.tx() as c:
        c.execute("UPDATE run SET used_tokens=32500 WHERE id=?", (rid,))
    assert eng.run(rid) == "FAILED"
    assert env.store.one("SELECT error_code FROM run WHERE id=?", rid)["error_code"] == "BUDGET_EXHAUSTED"
    assert env.store.one("SELECT COUNT(*) n FROM model_call WHERE run_id=?", rid)["n"] == 0


def crash_at(point):
    def hook(p):
        if p == point:
            raise CrashForTest(p)
    return hook


def test_crash_mid_step_resumes_without_duplicates(env):
    eng, rid = env.start(crash_hook=crash_at("claimed:work/1"))
    with pytest.raises(CrashForTest):
        eng.run(rid)
    # Before the lease expires a new worker leaves the step alone (its owner is this live process).
    assert env.engine().run(rid) in ("RUNNING", "WAITING_APPROVAL")
    st = env.store.one("SELECT * FROM step WHERE run_id=? AND node_id='work' AND iter='1'", rid)
    assert st["status"] == "LEASED"
    env.clock.t += 31
    assert env.engine().run(rid) == "WAITING_APPROVAL"
    rows = env.store.all("SELECT node_id, iter FROM step WHERE run_id=?", rid)
    assert len(rows) == len(set((r["node_id"], r["iter"]) for r in rows))
    ev = env.store.all("SELECT node FROM event WHERE run_id=? AND kind='step.succeeded'", rid)
    assert [e["node"] for e in ev].count("work/1") == 1
    assert "lease.reclaimed" in kinds(env.store, rid)


def test_stale_worker_cannot_commit(env):
    eng_a, rid = env.start()
    run = env.store.one("SELECT * FROM run WHERE id=?", rid)
    step = env.store.one("SELECT * FROM step WHERE run_id=? AND node_id='start'", rid)
    claimed = eng_a._claim(run, step)
    env.clock.t += 31
    eng_b = env.engine()
    eng_b._reclaim(env.store.one("SELECT * FROM run WHERE id=?", rid))
    step2 = env.store.one("SELECT * FROM step WHERE id=?", step["id"])
    eng_b._execute(run, eng_b._claim(run, step2))
    from agentfoundry.engine import StepResult
    eng_a._commit(run, claimed, StepResult({"goal": "tampered", "notes": []}))
    final = env.store.one("SELECT * FROM step WHERE id=?", step["id"])
    assert final["lease_epoch"] == 2 and "tampered" not in final["output_json"]
    assert "step.stale_commit_rejected" in kinds(env.store, rid)


def test_cancel_stops_future_steps(env):
    eng, rid = env.start()
    eng.cancel(rid, env.uid)
    assert eng.run(rid) == "CANCELLED"
    assert env.store.one("SELECT COUNT(*) n FROM model_call WHERE run_id=?", rid)["n"] == 0


def test_cancel_while_waiting_for_approval(env):
    eng, rid = env.start()
    eng.run(rid)
    eng.cancel(rid, env.uid)
    assert state(env.store, rid) == "CANCELLED"
    assert service.pending_approvals(env.store, env.ws) == []


def test_denied_approval_fails_the_run_and_writes_nothing(env):
    eng, rid = env.start()
    eng.run(rid)
    a = service.pending_approvals(env.store, env.ws)[0]
    broker.decide(env.store, a["approval_id"], env.uid, a["intent_digest"], "deny", env.clock())
    assert env.engine().after_decision(rid) == "FAILED"
    assert env.store.one("SELECT error_code FROM run WHERE id=?", rid)["error_code"] == "POLICY_DENIED"
    assert not (env.home / "outputs" / env.ws).exists()


def test_single_agent_baseline_runs(env):
    vid, _ = service.publish_workflow(env.store, env.ws, env.uid, service.template_text("single_agent"))
    eng, rid = env.start(vid=vid)
    assert eng.run(rid) == "WAITING_APPROVAL"
    assert approve(env, rid) == "SUCCEEDED"


def test_operator_role_needed_to_start(env):
    viewer, _ = env.store.add_user(env.ws, "vic", ["viewer"])
    with pytest.raises(PermissionError):
        env.engine().start_run(env.ws, env.vid, {"goal": "goal here", "notes": env.ids}, viewer, "scripted")


def test_inputs_are_checked_at_admission(env):
    eng = env.engine()
    with pytest.raises(ValueError):
        eng.start_run(env.ws, env.vid, {"goal": "x", "notes": env.ids}, env.uid, "scripted")
    with pytest.raises(KeyError):
        eng.start_run(env.ws, env.vid, {"goal": "a goal", "notes": ["a_000000000000"]}, env.uid, "scripted")
    with pytest.raises(ValueError):
        env.store.put_artifact(env.ws, b"x" * (1024 * 1024 + 1), "big")


def test_killed_process_is_recovered_by_a_new_process(tmp_path):
    home = str(tmp_path / "h")
    base = [sys.executable, "-m", "agentfoundry", "--home", home]
    envv = {**os.environ, "AF_TEST_CRASH": "claimed:work/1"}
    p = subprocess.run([*base, "run"], env=envv, capture_output=True, text=True, timeout=60)
    assert p.returncode == 77
    from agentfoundry.store import Store
    s = Store(home)
    rid = s.one("SELECT id FROM run")["id"]
    assert s.one("SELECT status FROM step WHERE run_id=? AND node_id='work' AND iter='1'", rid)["status"] == "LEASED"
    s.close()
    envv.pop("AF_TEST_CRASH")
    p = subprocess.run([*base, "resume", rid], env=envv, capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stdout + p.stderr
    assert "WAITING_APPROVAL" in p.stdout
