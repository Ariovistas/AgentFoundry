import json

import pytest

from agentfoundry import broker, service
from agentfoundry.broker import ApprovalError, check_read, output_key
from agentfoundry.engine import CrashForTest

from conftest import kinds


def waiting(env):
    eng, rid = env.start()
    eng.run(rid)
    return rid, service.pending_approvals(env.store, env.ws)[0]


def test_only_a_human_reviewer_with_the_current_digest_can_approve(env):
    _rid, a = waiting(env)
    bot, _ = env.store.add_user(env.ws, "bot", ["reviewer", "admin"], kind="model")
    viewer, _ = env.store.add_user(env.ws, "vi", ["viewer"])
    cases = [(bot, a["intent_digest"], "NOT_HUMAN"), (viewer, a["intent_digest"], "FORBIDDEN"),
             (env.uid, "f" * 64, "STALE_INTENT")]
    for who, dg, code in cases:
        with pytest.raises(ApprovalError) as exc:
            broker.decide(env.store, a["approval_id"], who, dg, "approve", env.clock())
        assert exc.value.code == code
    broker.decide(env.store, a["approval_id"], env.uid, a["intent_digest"], "approve", env.clock())
    with pytest.raises(ApprovalError) as exc:
        broker.decide(env.store, a["approval_id"], env.uid, a["intent_digest"], "approve", env.clock())
    assert exc.value.code == "ALREADY_DECIDED"


def test_user_from_another_workspace_sees_not_found(env):
    _rid, a = waiting(env)
    _other_ws, _, _ = env.store.bootstrap("other", "outsider")
    outsider = env.store.one("SELECT id FROM user WHERE name='outsider'")["id"]
    with pytest.raises(ApprovalError) as exc:
        broker.decide(env.store, a["approval_id"], outsider, a["intent_digest"], "approve", env.clock())
    assert exc.value.code == "NOT_FOUND"


def test_expired_request_cannot_be_approved(env):
    _rid, a = waiting(env)
    env.clock.t += 24 * 3600 + 5
    with pytest.raises(ApprovalError) as exc:
        broker.decide(env.store, a["approval_id"], env.uid, a["intent_digest"], "approve", env.clock())
    assert exc.value.code == "EXPIRED"


def test_policy_change_invalidates_pending_approval(env):
    _rid, a = waiting(env)
    env.store.bump_policy(env.ws)
    with pytest.raises(ApprovalError) as exc:
        broker.decide(env.store, a["approval_id"], env.uid, a["intent_digest"], "approve", env.clock())
    assert exc.value.code == "POLICY_CHANGED"


def test_revoking_the_reviewer_blocks_dispatch(env):
    rid, a = waiting(env)
    rev, _ = env.store.add_user(env.ws, "rita", ["reviewer"])
    broker.decide(env.store, a["approval_id"], rev, a["intent_digest"], "approve", env.clock())
    env.store.revoke_role(env.ws, rev, "reviewer")
    assert env.engine().after_decision(rid) == "FAILED"
    run = env.store.one("SELECT * FROM run WHERE id=?", rid)
    assert run["error_code"] == "POLICY_DENIED" and "REVIEWER_REVOKED" in run["error"]
    assert not (env.home / "outputs" / env.ws).exists()


def test_report_changed_after_approval_is_refused(env):
    rid, a = waiting(env)
    broker.decide(env.store, a["approval_id"], env.uid, a["intent_digest"], "approve", env.clock())
    row = env.store.one("SELECT id, output_json FROM step WHERE run_id=? AND node_id='review'", rid)
    out = json.loads(row["output_json"])
    out["report"]["title"] = "Summary: everything is fine"
    with env.store.tx() as c:
        c.execute("UPDATE step SET output_json=? WHERE id=?", (json.dumps(out), row["id"]))
    assert env.engine().after_decision(rid) == "FAILED"
    assert "ARGS_CHANGED" in env.store.one("SELECT error FROM run WHERE id=?", rid)["error"]
    assert env.store.one("SELECT state FROM action WHERE run_id=?", rid)["state"] == "INVALIDATED"


def test_an_approval_is_used_once(env):
    rid, a = waiting(env)
    broker.decide(env.store, a["approval_id"], env.uid, a["intent_digest"], "approve", env.clock())
    env.engine().after_decision(rid)
    run = env.store.one("SELECT * FROM run WHERE id=?", rid)
    args = json.loads(env.store.one("SELECT args_json FROM action WHERE run_id=?", rid)["args_json"])
    with pytest.raises(ApprovalError) as exc, env.store.tx() as c:
        broker.authorize_effect(env.store, c, run, "publish", 1, args, env.clock())
    assert exc.value.code == "CONSUMED"


def test_read_policy_denies_paths_unknown_tools_and_foreign_artifacts():
    allowed = {"a_111111111111"}
    assert check_read("read_note", {"artifact_id": "../../etc/passwd"}, ["read_note"], allowed).reason == "ARGS_INVALID"
    assert check_read("read_note", {"artifact_id": "a_222222222222"}, ["read_note"], allowed).reason == "RESOURCE_NOT_IN_RUN"
    assert check_read("shell", {"cmd": "ls"}, ["shell"], allowed).reason == "TOOL_UNKNOWN"
    assert check_read("search_notes", {"query": "x"}, ["read_note"], allowed).reason == "TOOL_NOT_DECLARED"
    assert check_read("read_note", {"artifact_id": "a_111111111111"}, ["read_note"], allowed).allowed


def test_publisher_never_overwrites_different_content(env):
    rid, a = waiting(env)
    key = output_key(env.ws, a["args"]["name"], a["args"]["report_sha256"])
    path = env.home / key
    path.parent.mkdir(parents=True)
    path.write_text("someone else's file")
    broker.decide(env.store, a["approval_id"], env.uid, a["intent_digest"], "approve", env.clock())
    assert env.engine().after_decision(rid) == "FAILED"
    assert env.store.one("SELECT error_code FROM run WHERE id=?", rid)["error_code"] == "STORAGE_FAILURE"
    assert path.read_text() == "someone else's file"


def _crash_after_publish(env):
    rid, a = waiting(env)
    broker.decide(env.store, a["approval_id"], env.uid, a["intent_digest"], "approve", env.clock())

    def hook(p):
        if p == "published:publish":
            raise CrashForTest(p)
    with pytest.raises(CrashForTest):
        env.engine(crash_hook=hook).after_decision(rid)
    env.clock.t += 31
    return rid, a


def test_crash_after_publish_is_reconciled_by_digest(env):
    rid, a = _crash_after_publish(env)
    assert env.engine().run(rid) == "SUCCEEDED"
    assert "effect.reconciled" in kinds(env.store, rid)
    rec = env.store.one("SELECT * FROM receipt")
    assert rec["effect_status"] == "reconciled" and rec["sha256"] == a["args"]["report_sha256"]


def test_crash_with_missing_object_needs_an_operator(env):
    rid, a = _crash_after_publish(env)
    (env.home / output_key(env.ws, a["args"]["name"], a["args"]["report_sha256"])).unlink()
    assert env.engine().run(rid) == "NEEDS_RECONCILIATION"
    assert "effect.unknown" in kinds(env.store, rid)
    assert not (env.home / output_key(env.ws, a["args"]["name"], a["args"]["report_sha256"])).exists()
