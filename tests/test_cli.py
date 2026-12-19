"""The command line, driven in-process against a temporary data folder."""
import json
import re

import pytest

from agentfoundry import __version__
from agentfoundry.cli import main


@pytest.fixture
def af(tmp_path, capsys):
    home = str(tmp_path / "h")

    def run(*args, rc=0):
        code = main(["--home", home, *args])
        out = capsys.readouterr().out
        assert code == rc, out
        return out
    run.home = home
    return run


def decide(af, verb="approve", *extra):
    out = af("approvals")
    ap = re.search(r"apr_[0-9a-f]{16}", out).group(0)
    dg = re.search(r"intent\s+([0-9a-f]{64})", out).group(1)
    return af(verb, ap, "--digest", dg[:12], *extra)


def test_approve_needs_the_digest(af):
    af("run")
    ap = re.search(r"apr_[0-9a-f]{16}", af("approvals")).group(0)
    assert "--digest" in af("approve", ap, rc=2)
    af("approve", ap, "--digest", "000000000000", rc=2)


def run_id(text):
    return re.search(r"run_[0-9a-f]{16}", text).group(0)


def test_version(capsys):
    with pytest.raises(SystemExit):
        main(["--version"])
    assert __version__ in capsys.readouterr().out


def test_init_and_migrate(af):
    af("init")
    assert "schema 2" in af("migrate")


@pytest.mark.parametrize("name", ["issue_triage", "structured_data_review", "document_synthesis"])
def test_validate_templates(af, name):
    assert "ok" in af("validate", name).lower()


def test_validate_rejects_bad_file(af, tmp_path):
    p = tmp_path / "bad.json"
    p.write_text(json.dumps({"schema_version": 1, "name": "x", "nodes": []}))
    assert main(["--home", af.home, "validate", str(p)]) != 0


def test_run_approve_and_inspect(af):
    out = af("run", "issue_triage", "--sample", "issues", "--goal", "Triage this week's issues")
    rid = run_id(out)
    assert "WAITING_APPROVAL" in out
    assert "SUCCEEDED" in decide(af, "approve", "--reason", "checked")
    assert "SUCCEEDED" in af("status", rid)
    assert "run.succeeded" in af("events", rid)
    assert "ok" in af("verify", rid).lower()
    assert "match" in af("replay", rid).lower()
    assert "start" in af("trace", rid)
    assert af("checkpoint", rid).startswith("OK")


def test_quiet_triage_and_fork(af):
    out = af("run", "issue_triage", "--sample", "issues", "--goal", "Triage this week's issues")
    rid = run_id(out)
    decide(af)
    out = af("fork", rid, "--at", "review")
    assert "steps reused" in out
    new = re.findall(r"run_[0-9a-f]{16}", out)[1]
    assert new != rid and "WAITING_APPROVAL" in out


def test_pause_resume_cancel(af):
    rid = run_id(af("run"))
    assert "PAUSED" in af("pause", rid)
    assert "WAITING_APPROVAL" in af("resume", rid)
    assert "CANCELLED" in af("cancel", rid)


def test_deny_fails_the_run(af):
    rid = run_id(af("run"))
    decide(af, "deny", "--reason", "not yet")
    assert "FAILED" in af("status", rid)


def test_data_review_run(af):
    out = af("run", "structured_data_review", "--sample", "datasets", "--goal", "Review the Q3 export")
    assert "WAITING_APPROVAL" in out


def test_import_folder_and_sample(af, tmp_path):
    d = tmp_path / "in"
    d.mkdir()
    (d / "a.md").write_text("# A\nalpha")
    (d / "b.json").write_text(json.dumps([{"id": 1}]))
    (d / "skip.bin").write_bytes(b"\0")
    out = af("import", str(d))
    assert out.count("a_") >= 2
    assert "a_" in af("import", "--sample", "datasets")


def test_memory_commands(af):
    mid = re.search(r"m[0-9a-f]{11}", af("memory", "add", "Pilot", "Harbor", "Lights", "pilot")).group(0)
    assert mid in af("memory", "list")
    assert "Pilot" in af("memory", "search", "harbor")
    af("memory", "delete", mid)
    assert mid not in af("memory", "list")


def test_export_and_verify_bundle(af, tmp_path):
    rid = run_id(af("run"))
    out = tmp_path / "b.zip"
    af("export", rid, "--out", str(out))
    assert out.exists()
    assert "ok" in af("verify-bundle", str(out)).lower()


def test_backup_restore(af, tmp_path):
    af("run")
    af("backup", str(tmp_path / "bk"))
    out = main(["--home", str(tmp_path / "restored"), "restore", str(tmp_path / "bk")])
    assert out == 0
    assert main(["--home", af.home, "backup", str(tmp_path / "bk")]) == 2


def test_retention_dry_run(af):
    af("import", "--sample", "notes")
    assert "would_remove" in af("retention", "--days", "0")


def test_eval_and_holdout(af, tmp_path):
    j = tmp_path / "e.json"
    out = af("eval", "--limit", "2", "--variants", "single-agent", "--json", str(j))
    assert "single-agent" in out
    assert json.loads(j.read_text())["split"] == "dev"


def test_v1_evaluate(af):
    assert "team" in af("evaluate").lower()


def test_mcp_commands(af):
    assert "ok" in af("mcp", "probe").lower()
    assert "Service level" in af("mcp", "lookup", "SLA")


def test_doctor_and_metrics(af):
    af("run")
    assert "[ok]" in af("doctor")
    assert "# TYPE" in af("metrics")


def test_users(af, monkeypatch):
    af("init")
    assert "token" in af("user", "add", "priya", "--roles", "reviewer")
    af("user", "grant", "priya", "--roles", "operator")
    assert "priya" in af("user", "list")
    af("user", "revoke", "priya", "--roles", "operator")
    monkeypatch.setenv("AF_NEW_PASSWORD", "short")
    assert main(["--home", af.home, "passwd"]) == 2
    monkeypatch.setenv("AF_NEW_PASSWORD", "long-enough-test-pass")
    af("passwd")


def test_errors_are_short(af):
    af("init")
    assert "error" in af("status", "run_missing", rc=2)


def test_quick_demo(tmp_path, capsys):
    assert main(["--home", str(tmp_path / "d"), "demo", "--quick"]) == 0
    out = capsys.readouterr().out
    assert "Inspect" in out and "SUCCEEDED" in out


def test_seed_is_idempotent(af):
    out = af("seed")
    assert "waiting" in out and "quiet" in out
    assert "nothing seeded" in af("seed")
    assert "WAITING_APPROVAL" in af("approvals") or "apr_" in af("approvals")
