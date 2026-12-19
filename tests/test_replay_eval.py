import json

import pytest

from agentfoundry import broker, service


def finished(env):
    eng, rid = env.start()
    eng.run(rid)
    a = service.pending_approvals(env.store, env.ws)[0]
    broker.decide(env.store, a["approval_id"], env.uid, a["intent_digest"], "approve", env.clock())
    assert env.engine().after_decision(rid) == "SUCCEEDED"
    return rid


def test_replay_matches_and_writes_nothing(env):
    rid = finished(env)
    before = sorted(p.name for p in (env.home / "outputs").rglob("*.md"))
    rep = service.replay(env.store, rid)
    assert rep["match"] and rep["effects_written"] == 0 and rep["steps_compared"] == 12
    assert sorted(p.name for p in (env.home / "outputs").rglob("*.md")) == before


def test_replay_finds_the_first_divergence(env):
    rid = finished(env)

    def tamper(calls, tools):
        rec = json.loads(calls[("work/0", 0)]["response_text"])
        rec["points"] = rec["points"][1:]
        calls[("work/0", 0)]["response_text"] = json.dumps(rec)

    rep = service.replay(env.store, rid, tamper=tamper)
    assert not rep["match"] and rep["first_divergence"]["step"] == "work/0"


def test_replay_uses_the_final_attempt_after_a_retry(env):
    from test_engine import Flaky
    eng, rid = env.start(Flaky(1))
    eng.run(rid)
    a = service.pending_approvals(env.store, env.ws)[0]
    broker.decide(env.store, a["approval_id"], env.uid, a["intent_digest"], "approve", env.clock())
    env.engine().after_decision(rid)
    assert service.replay(env.store, rid)["match"]


def test_only_succeeded_runs_replay(env):
    eng, rid = env.start()
    eng.run(rid)
    with pytest.raises(ValueError):
        service.replay(env.store, rid)


def test_evaluation_reports_intervals_and_no_overclaiming(env):
    res = service.evaluate(env.store, env.ws, env.uid, "scripted")
    assert res["cases"] == 8
    for v in res["variants"].values():
        lo, hi = v["wilson95"]
        assert v["n"] == 8 and 0 <= lo <= v["rate"] <= hi <= 1
        assert v["unsupported_claims"] == 0
    assert "no superiority claim" in res["paired_difference"]["verdict"]
    single = {r["case"]: r for r in res["rows"]["single-agent"]}
    assert not single["doc-02"]["success"]  # its context budget cut off the third note


def test_wilson_interval():
    assert service.wilson(0, 0) == (0.0, 0.0)
    lo, hi = service.wilson(8, 8)
    assert hi == 1.0 and 0.6 < lo < 0.7
