"""HTTP API: sessions and CSRF, security headers, workspaces, runs, memory, tools, eval and admin."""
import io
import json
import time
import zipfile

import pytest
from fastapi.testclient import TestClient

from agentfoundry import service
from agentfoundry.api import create_app
from agentfoundry.store import Store

PW = "test-only-password-1"


@pytest.fixture
def app_home(tmp_path):
    home = tmp_path / "h"
    app = create_app(str(home), admin_password=PW)
    s = Store(home)
    ws = s.workspace_id("demo")
    uid = s.one("SELECT id FROM user WHERE name='local'")["id"]
    token = s.rotate_token(uid)
    _, viewer = s.add_user(ws, "viewer", ["viewer"])
    s.close()
    return app, home, token, viewer


@pytest.fixture
def c(app_home):
    app, _, token, _ = app_home
    cl = TestClient(app)
    cl.headers.update({"Authorization": f"Bearer {token}"})
    return cl


def wait_for(c, rid, states, timeout=20):
    end = time.time() + timeout
    st = None
    while time.time() < end:
        st = c.get(f"/api/v1/runs/{rid}").json()["state"]
        if st in states:
            return st
        time.sleep(0.05)
    raise AssertionError(f"run stuck in {st}")


def publish(c, name):
    r = c.post("/api/v1/versions", content=service.template_text(name))
    assert r.status_code == 201, r.text
    return r.json()["version"]


def start(c, name="document_synthesis", sample="notes", goal="Summarise the Harbor Lights pilot", slice_=None):
    vid = publish(c, name)
    ids = c.post(f"/api/v1/notes/sample?set={sample}").json()["ids"]
    if slice_ is not None:
        ids = ids[slice_:]
    r = c.post(f"/api/v1/versions/{vid}/runs", json={"goal": goal, "notes": ids})
    assert r.status_code == 202, r.text
    return r.json()["run"]


def approve_all(c, rid):
    for ap in c.get("/api/v1/approvals").json():
        if ap["run_id"] == rid:
            r = c.post(f"/api/v1/approvals/{ap['approval_id']}/decision",
                       json={"intent_digest": ap["intent_digest"], "decision": "approve", "reason": "checked"})
            assert r.status_code == 200, r.text


# ----- health, headers, static ------------------------------------------------------------------
def test_health_and_ready_need_no_login(app_home):
    cl = TestClient(app_home[0])
    assert cl.get("/api/v1/health").json()["status"] == "ok"
    r = cl.get("/readyz").json()
    assert r["status"] == "ready" and r["schema_version"] == 2


def test_security_headers_on_every_response(c):
    for path in ("/", "/api/v1/health", "/static/app.js"):
        h = c.get(path).headers
        assert "script-src 'self'" in h["content-security-policy"]
        assert "frame-ancestors 'none'" in h["content-security-policy"]
        assert h["x-content-type-options"] == "nosniff"
        assert h["x-frame-options"] == "DENY"
        assert h["referrer-policy"] == "no-referrer"


def test_ui_shell_has_no_inline_script(c):
    html = c.get("/").text
    assert "<title>AgentFoundry</title>" in html
    assert "<script>" not in html and "onclick=" not in html and " style=" not in html


@pytest.mark.parametrize("name,ctype", [("app.js", "javascript"), ("style.css", "css"), ("favicon.svg", "svg")])
def test_static_files(c, name, ctype):
    r = c.get(f"/static/{name}")
    assert r.status_code == 200 and ctype in r.headers["content-type"]


def test_static_rejects_other_names(c):
    assert c.get("/static/..%2Fapi.py").status_code == 404
    assert c.get("/static/secret.txt").status_code == 404


def test_metrics_need_login(app_home, c):
    assert TestClient(app_home[0]).get("/metrics").status_code == 401
    assert "# TYPE" in c.get("/metrics").text


# ----- sessions and CSRF ------------------------------------------------------------------------
def test_cookie_login_needs_csrf_for_writes(app_home):
    cl = TestClient(app_home[0])
    assert cl.post("/api/v1/login", json={"name": "local", "password": "wrong-one-here"}).status_code == 401
    r = cl.post("/api/v1/login", json={"name": "local", "password": PW})
    assert r.status_code == 200
    csrf = r.json()["csrf"]
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie
    assert cl.get("/api/v1/me").json()["via"] == "session"
    r = cl.post("/api/v1/memory", json={"title": "t", "content": "c"})
    assert r.status_code == 403 and r.json()["code"] == "CSRF"
    r = cl.post("/api/v1/memory", json={"title": "t", "content": "c"}, headers={"X-CSRF-Token": "nope"})
    assert r.status_code == 403
    r = cl.post("/api/v1/memory", json={"title": "t", "content": "c"}, headers={"X-CSRF-Token": csrf})
    assert r.status_code == 201
    assert cl.get("/api/v1/session").json()["csrf"] == csrf
    cl.post("/api/v1/logout", headers={"X-CSRF-Token": csrf})
    assert cl.get("/api/v1/me").status_code == 401
    assert cl.get("/api/v1/session").status_code == 401


def test_bad_bearer_token(app_home):
    cl = TestClient(app_home[0])
    assert cl.get("/api/v1/me", headers={"Authorization": "Bearer nope"}).status_code == 401


def test_workspace_header(app_home, c):
    assert c.get("/api/v1/me", headers={"X-Workspace": "nowhere"}).status_code == 404
    s = Store(app_home[1])
    uid = s.one("SELECT id FROM user WHERE name='local'")["id"]
    _other, tok = s.add_user(s.workspace_id("demo"), "outsider", ["viewer"])
    s.create_workspace("lab", uid)
    s.close()
    assert c.get("/api/v1/me", headers={"X-Workspace": "lab"}).json()["workspace"] == "lab"
    r = c.get("/api/v1/me", headers={"X-Workspace": "lab", "Authorization": f"Bearer {tok}"})
    assert r.status_code == 403


def test_me_lists_roles(c):
    me = c.get("/api/v1/me").json()
    assert {"admin", "operator", "reviewer"} <= set(me["roles"]) and me["via"] == "token"


# ----- workflows and drafts ---------------------------------------------------------------------
def test_validate_reports_diagnostics(c):
    d = json.loads(service.template_text("issue_triage"))
    assert c.post("/api/v1/validate", json=d).json()["ok"] is True
    d["nodes"][5]["when"] = {"ref": "plan.tasks", "is": True}
    r = c.post("/api/v1/validate", json=d)
    assert r.status_code == 422 and any(x["code"] == "GUARD_INVALID" for x in r.json()["details"])


def test_workflows_include_graph_details(c):
    publish(c, "issue_triage")
    wf = next(w for w in c.get("/api/v1/workflows").json() if w["name"] == "issue-triage")
    nodes = wf["nodes"]
    assert wf["order"][0] == "start" and wf["limits"]["max_wall_seconds"] == 300
    assert nodes["review"]["when"]["ref"] == "severity.passed"
    assert "gather" in nodes["severity"]["preds"]


def test_templates_listed(c):
    t = c.get("/api/v1/templates").json()
    assert {"issue_triage", "structured_data_review", "document_synthesis"} <= set(t)
    assert t["issue_triage"]["name"] == "issue-triage"


def test_version_diff(c):
    a = publish(c, "issue_triage")
    d = json.loads(service.template_text("issue_triage"))
    d["limits"]["max_steps"] = 30
    d["nodes"] = [n for n in d["nodes"] if n["id"] != "quiet"]
    d["nodes"].append({"id": "done", "kind": "end", "inputs": {"result": {"ref": "digest.report"}}})
    b = c.post("/api/v1/versions", json=d).json()["version"]
    r = c.get(f"/api/v1/versions/{a}/diff/{b}").json()
    assert r["added"] == ["done"] and r["removed"] == ["quiet"] and r["same_digest"] is False
    assert "max_steps" in r["limits"]
    assert c.get(f"/api/v1/versions/{a}/diff/{a}").json()["same_digest"] is True


def test_drafts_use_revisions(c):
    body = service.template_text("issue_triage")
    r = c.put("/api/v1/drafts/triage", content=body)
    assert r.status_code == 200 and r.json()["revision"] == 1
    r = c.put("/api/v1/drafts/triage", content=body, headers={"If-Match": "1"})
    assert r.json()["revision"] == 2
    r = c.put("/api/v1/drafts/triage", content=body, headers={"If-Match": "1"})
    assert r.status_code == 409 and r.json()["code"] == "REVISION_CONFLICT"
    assert c.get("/api/v1/drafts").json()[0]["revision"] == 2
    assert c.get("/api/v1/drafts/triage").status_code == 200
    assert c.get("/api/v1/drafts/none").status_code == 404


# ----- notes ------------------------------------------------------------------------------------
def test_notes_upload_and_read(c):
    r = c.post("/api/v1/notes", json={"name": "a.md", "text": "# Hello\nworld"})
    assert r.status_code == 201
    aid = r.json()["ids"][0]
    assert "Hello" in c.get(f"/api/v1/artifacts/{aid}").text
    assert any(n["id"] == aid for n in c.get("/api/v1/notes").json())
    assert c.post("/api/v1/notes", json={"name": "a.md", "text": "   "}).status_code == 400
    assert c.get("/api/v1/artifacts/a_missing").status_code == 404


@pytest.mark.parametrize("set_", ["notes", "issues", "datasets"])
def test_sample_sets(c, set_):
    assert c.post(f"/api/v1/notes/sample?set={set_}").json()["ids"]


def test_unknown_sample_set(c):
    assert c.post("/api/v1/notes/sample?set=nope").status_code == 404


def test_viewer_cannot_upload(app_home, c):
    r = c.post("/api/v1/notes", json={"name": "a.md", "text": "x"},
               headers={"Authorization": f"Bearer {app_home[3]}"})
    assert r.status_code == 403


# ----- runs -------------------------------------------------------------------------------------
def test_run_lifecycle_report_trace_verify_export(c):
    rid = start(c)
    assert wait_for(c, rid, {"WAITING_APPROVAL"}) == "WAITING_APPROVAL"
    approve_all(c, rid)
    assert wait_for(c, rid, {"SUCCEEDED"}) == "SUCCEEDED"
    assert c.get(f"/api/v1/runs/{rid}/report").text.startswith("# Summary:")
    tr = c.get(f"/api/v1/runs/{rid}/trace").json()
    assert tr and tr[0]["step"] == "start"
    v = c.get(f"/api/v1/runs/{rid}/verify").json()
    assert json.dumps(v).count("true") >= 2
    r = c.get(f"/api/v1/runs/{rid}/export")
    assert r.status_code == 200 and "manifest.json" in zipfile.ZipFile(io.BytesIO(r.content)).namelist()
    assert c.post(f"/api/v1/runs/{rid}/replay").json()["match"] is True
    assert c.post(f"/api/v1/runs/{rid}/remember").status_code == 201
    runs = c.get("/api/v1/runs?limit=5").json()
    assert any(rid in json.dumps(x) for x in runs)


def test_events_after_cursor(c):
    rid = start(c, "issue_triage", "issues", "Triage the docs typo", 3)
    wait_for(c, rid, {"SUCCEEDED"})
    ev = c.get(f"/api/v1/runs/{rid}/events").json()
    later = c.get(f"/api/v1/runs/{rid}/events?after={ev[2]['seq']}").json()
    assert later[0]["seq"] == ev[3]["seq"]


def test_sse_stream_replays_journal_and_ends(c):
    rid = start(c, "issue_triage", "issues", "Triage the docs typo", 3)
    wait_for(c, rid, {"SUCCEEDED"})
    r = c.get(f"/api/v1/runs/{rid}/stream?max_seconds=1")
    assert r.headers["content-type"].startswith("text/event-stream")
    assert "event: journal" in r.text and "event: end" in r.text
    r2 = c.get(f"/api/v1/runs/{rid}/stream?max_seconds=1", headers={"Last-Event-ID": "5"})
    assert "id: 5\n" not in r2.text and "id: 6" in r2.text


def test_triage_quiet_run_skips_review(c):
    rid = start(c, "issue_triage", "issues", "Triage the docs typo", 3)
    assert wait_for(c, rid, {"SUCCEEDED", "FAILED"}) == "SUCCEEDED"
    run = c.get(f"/api/v1/runs/{rid}").json()
    assert "SKIPPED" in json.dumps(run)


def test_pause_resume_and_bad_state(c):
    rid = start(c)
    wait_for(c, rid, {"WAITING_APPROVAL"})
    assert c.post(f"/api/v1/runs/{rid}/pause").status_code == 202
    assert c.post(f"/api/v1/runs/{rid}/pause").status_code == 409
    assert c.post(f"/api/v1/runs/{rid}/resume").status_code == 202
    assert wait_for(c, rid, {"WAITING_APPROVAL"}) == "WAITING_APPROVAL"


def test_fork_endpoint(c):
    rid = start(c, "issue_triage", "issues", "Triage the docs typo", 3)
    wait_for(c, rid, {"SUCCEEDED"})
    r = c.post(f"/api/v1/runs/{rid}/fork", json={"at": "severity"})
    assert r.status_code == 202
    assert wait_for(c, r.json()["run"], {"SUCCEEDED"}) == "SUCCEEDED"
    assert c.post(f"/api/v1/runs/{rid}/fork", json={"at": "start"}).status_code == 409


def test_cancel_and_not_found(c):
    rid = start(c)
    wait_for(c, rid, {"WAITING_APPROVAL"})
    assert c.post(f"/api/v1/runs/{rid}/cancel").status_code == 202
    assert wait_for(c, rid, {"CANCELLED"}) == "CANCELLED"
    assert c.get("/api/v1/runs/run_nope").status_code == 404
    assert c.post(f"/api/v1/runs/{rid}/remember").status_code == 409


def test_viewer_cannot_start_or_decide(app_home, c):
    vid = publish(c, "document_synthesis")
    ids = c.post("/api/v1/notes/sample").json()["ids"]
    h = {"Authorization": f"Bearer {app_home[3]}"}
    r = c.post(f"/api/v1/versions/{vid}/runs", json={"goal": "Summarise", "notes": ids}, headers=h)
    assert r.status_code == 403


def test_bad_run_inputs(c):
    vid = publish(c, "document_synthesis")
    assert c.post(f"/api/v1/versions/{vid}/runs", json={"goal": "x", "notes": []}).status_code in (400, 422)
    assert c.post("/api/v1/versions/v_missing/runs", json={"goal": "hello", "notes": []}).status_code == 404


# ----- memory -----------------------------------------------------------------------------------
def test_memory_api(c):
    r = c.post("/api/v1/memory", json={"title": "Pilot", "content": "Harbor Lights pilot cut costs", "ttl_days": 30})
    mid = r.json()["id"]
    assert c.get("/api/v1/memory?q=harbor").json()[0]["id"] == mid
    assert c.get("/api/v1/memory").json()[0]["id"] == mid
    assert c.post("/api/v1/memory", json={"title": "x", "content": "y", "ttl_days": 0}).status_code == 400
    assert c.post("/api/v1/memory", json={"title": "", "content": "y"}).status_code == 400
    assert c.delete(f"/api/v1/memory/{mid}").status_code == 200
    assert c.delete(f"/api/v1/memory/{mid}").status_code == 404
    assert c.get("/api/v1/admin/tombstones").json()[0]["ref"] == mid


# ----- tools and MCP ----------------------------------------------------------------------------
def test_tools_listing_counts_calls(c):
    rid = start(c, "issue_triage", "issues", "Triage the docs typo", 3)
    wait_for(c, rid, {"SUCCEEDED"})
    tools = {t["tool_id"]: t for t in c.get("/api/v1/tools").json()["tools"]}
    assert "publish_report" in tools and tools["publish_report"]["effect"] == "OWNED_WRITE"
    assert sum(t["allowed_calls"] for t in tools.values()) > 0


def test_mcp_status(c):
    r = c.get("/api/v1/tools/mcp").json()
    assert r["probe"]["ok"] is True and set(r["pinned"]) == {"glossary_lookup", "word_stats"}


# ----- evaluation -------------------------------------------------------------------------------
def test_eval_api_dev_only(c):
    assert c.post("/api/v1/evaluations", json={"split": "holdout"}).json()["code"] == "HOLDOUT_CLI_ONLY"
    assert c.post("/api/v1/evaluations", json={"limit": 0}).status_code == 400
    r = c.post("/api/v1/evaluations", json={"limit": 3})
    assert r.status_code == 201 and "rows" not in r.json()
    assert c.get("/api/v1/evaluations").json()


# ----- admin ------------------------------------------------------------------------------------
def test_admin_members_and_roles(app_home, c):
    r = c.post("/api/v1/admin/members", json={"name": "priya", "roles": ["reviewer"]})
    assert r.status_code == 201 and r.json()["token"]
    pid = r.json()["id"]
    r = c.post("/api/v1/admin/members", json={"name": "priya", "roles": ["operator"]})
    assert "token" not in r.json() and "operator" in r.json()["roles"]
    assert c.post("/api/v1/admin/members", json={"name": "bad name", "roles": ["reviewer"]}).status_code == 400
    assert c.post("/api/v1/admin/members", json={"name": "x", "roles": ["wizard"]}).status_code == 400
    assert c.delete(f"/api/v1/admin/members/{pid}/roles/operator").json()["removed"] == "operator"
    me = c.get("/api/v1/me").json()
    local = next(m for m in c.get("/api/v1/admin/members").json() if m["name"] == "local")
    assert "admin" in me["roles"]
    assert c.delete(f"/api/v1/admin/members/{local['id']}/roles/admin").status_code == 409
    kinds = [a["kind"] for a in c.get("/api/v1/admin/audit").json()]
    assert "member.added" in kinds


def test_admin_routes_need_admin(app_home):
    cl = TestClient(app_home[0])
    cl.headers.update({"Authorization": f"Bearer {app_home[3]}"})
    for path in ("/api/v1/admin/members", "/api/v1/admin/audit", "/api/v1/admin/tombstones"):
        assert cl.get(path).status_code == 403


def test_retention_defaults_to_dry_run(c):
    c.post("/api/v1/notes/sample")
    r = c.post("/api/v1/admin/retention", json={"older_than_days": 0}).json()
    assert "would_remove" in r
    assert c.post("/api/v1/admin/retention", json={"older_than_days": -1}).status_code == 400
    assert c.post("/api/v1/admin/retention", json={"older_than_days": True}).status_code == 400
