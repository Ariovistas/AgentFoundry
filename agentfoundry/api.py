"""HTTP API and the workbench UI (plan section "HTTP contracts").

Binds to loopback by default. Two ways in:
- API clients and the CLI send a token as `Authorization: Bearer <token>`.
- The browser UI signs in with a password and gets an HttpOnly, SameSite=Strict session cookie.
  Every unsafe request made with that cookie must also carry the matching `X-CSRF-Token`.

Roles are checked server-side on every route. Objects from another workspace answer 404, so their
existence is not revealed. The workspace comes from the `X-Workspace` header (default: the one the
server was started with) and the caller must be a member of it.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from importlib import resources
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, StreamingResponse

from agentfoundry import __version__, broker, service
from agentfoundry.canonical import digest
from agentfoundry.checkpoint import verify_projection
from agentfoundry.compiler import compile_workflow
from agentfoundry.engine import Engine
from agentfoundry.models import ModelUnsupported, make_model
from agentfoundry.store import ROLES, SCHEMA_VERSION, TERMINAL_RUN, DraftConflict, Store

COOKIE = "af_session"
UNSAFE = {"POST", "PUT", "PATCH", "DELETE"}
STATIC = {"app.js": "application/javascript", "style.css": "text/css", "favicon.svg": "image/svg+xml"}
CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; "
       "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")


def create_app(home: str, workspace: str = "demo", admin_password: str | None = None) -> FastAPI:
    app = FastAPI(title="AgentFoundry", version=__version__)
    boot = Store(home)
    _, boot_uid, _ = boot.bootstrap(workspace)
    if admin_password and not boot.one("SELECT password_hash FROM user WHERE id=?", boot_uid)["password_hash"]:
        boot.set_password(boot_uid, admin_password)
    boot.close()
    local = threading.local()
    run_locks: dict[str, threading.Lock] = {}
    started = time.time()

    def store() -> Store:
        if not hasattr(local, "store"):
            local.store = Store(home)
        return local.store

    def error(status: int, code: str, message: str, details: list | None = None) -> HTTPException:
        return HTTPException(status, {"code": code, "message": message, "details": details or []})

    @app.exception_handler(HTTPException)
    async def _err(request: Request, exc: HTTPException):
        body = exc.detail if isinstance(exc.detail, dict) else {"code": "ERROR", "message": str(exc.detail)}
        body.setdefault("details", [])
        body["request_id"] = f"req_{int(time.time() * 1000) % 10**10}"
        return JSONResponse(body, status_code=exc.status_code)

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        resp = await call_next(request)
        resp.headers["Content-Security-Policy"] = CSP
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers.setdefault("Cache-Control", "no-store")
        return resp

    def user(request: Request, authorization: str = Header(default=""),
             x_workspace: str = Header(default=""), x_csrf_token: str = Header(default="")) -> dict[str, Any]:
        s = store()
        token = authorization.removeprefix("Bearer ").strip()
        via = "token"
        u = s.user_by_token(token) if token else None
        uid = u["id"] if u is not None else None
        name = u["name"] if u is not None else None
        if u is None and request.cookies.get(COOKIE):
            ses = s.session(request.cookies[COOKIE])
            if ses is not None:
                if request.method in UNSAFE and x_csrf_token != ses["csrf"]:
                    raise error(403, "CSRF", "missing or wrong X-CSRF-Token for a cookie session")
                uid, name, via = ses["user_id"], ses["name"], "session"
        if uid is None:
            raise error(401, "UNAUTHENTICATED", "missing or invalid session token")
        try:
            ws = s.workspace_id(x_workspace or workspace)
        except KeyError:
            raise error(404, "NOT_FOUND", "no such workspace") from None
        roles = s.roles(ws, uid)
        if not roles:
            raise error(403, "FORBIDDEN", "you are not a member of this workspace")
        return {"id": uid, "name": name, "ws": ws, "ws_name": x_workspace or workspace, "roles": roles, "via": via}

    def need(u: dict, role: str) -> None:
        if role not in u["roles"]:
            raise error(403, "FORBIDDEN", f"needs the {role} role")

    def own_run(u: dict, run_id: str) -> Any:
        row = store().one("SELECT * FROM run WHERE id=? AND workspace_id=?", run_id, u["ws"])
        if row is None:
            raise error(404, "NOT_FOUND", "no such run")
        return row

    def drive(run_id: str, fn) -> None:
        lock = run_locks.setdefault(run_id, threading.Lock())

        def go() -> None:
            with lock:
                s = Store(home)
                try:
                    fn(s)
                finally:
                    s.close()
        threading.Thread(target=go, daemon=True).start()

    def engine_for(s: Store, run_id: str) -> Engine:
        profile = s.one("SELECT model_profile FROM run WHERE id=?", run_id)["model_profile"]
        return Engine(s, make_model(profile))

    async def json_body(request: Request) -> dict:
        raw = await request.body()
        if not raw:
            return {}
        try:
            body = json.loads(raw)
        except ValueError:
            raise error(400, "BAD_INPUT", "body must be JSON") from None
        if not isinstance(body, dict):
            raise error(400, "BAD_INPUT", "body must be a JSON object")
        return body

    # ----- pages and health ---------------------------------------------------------------------
    @app.get("/", response_class=HTMLResponse)
    def index() -> str:
        return resources.files("agentfoundry").joinpath("static/index.html").read_text()

    @app.get("/static/{name}")
    def static(name: str) -> Response:
        if name not in STATIC:
            raise error(404, "NOT_FOUND", "no such file")
        body = resources.files("agentfoundry").joinpath(f"static/{name}").read_bytes()
        return Response(body, media_type=STATIC[name], headers={"Cache-Control": "no-cache"})

    @app.get("/api/v1/health")
    def health() -> dict:
        return {"status": "ok", "version": __version__}

    @app.get("/readyz")
    def readyz() -> dict:
        s = store()
        version = s.schema_version()
        if version != SCHEMA_VERSION:
            raise error(503, "NOT_READY", f"schema {version}, expected {SCHEMA_VERSION}")
        s.one("SELECT 1")
        return {"status": "ready", "schema_version": version, "uptime_s": int(time.time() - started)}

    @app.get("/metrics", response_class=PlainTextResponse)
    def prom(u: dict = Depends(user)) -> str:
        return service.metrics(store())

    # ----- sessions -----------------------------------------------------------------------------
    @app.post("/api/v1/login")
    async def login(request: Request, response: Response) -> dict:
        body = await json_body(request)
        res = store().login(str(body.get("name", ""))[:80], str(body.get("password", ""))[:200])
        if res is None:
            raise error(401, "BAD_LOGIN", "wrong name or password")
        token, csrf, uid = res
        response.set_cookie(COOKIE, token, httponly=True, samesite="strict", secure=request.url.scheme == "https",
                            max_age=8 * 3600, path="/")
        return {"csrf": csrf, "workspaces": store().workspaces_for(uid)}

    @app.post("/api/v1/logout")
    def logout(request: Request, response: Response, u: dict = Depends(user)) -> dict:
        if request.cookies.get(COOKIE):
            store().logout(request.cookies[COOKIE])
        response.delete_cookie(COOKIE, path="/")
        return {"ok": True}

    @app.get("/api/v1/session")
    def session_info(request: Request) -> dict:
        ses = store().session(request.cookies.get(COOKIE, "")) if request.cookies.get(COOKIE) else None
        if ses is None:
            raise error(401, "UNAUTHENTICATED", "not signed in")
        return {"name": ses["name"], "csrf": ses["csrf"], "workspaces": store().workspaces_for(ses["user_id"])}

    @app.get("/api/v1/me")
    def me(u: dict = Depends(user)) -> dict:
        return {"name": u["name"], "roles": sorted(u["roles"]), "workspace": u["ws_name"],
                "workspaces": store().workspaces_for(u["id"]), "via": u["via"]}

    # ----- workflows ----------------------------------------------------------------------------
    @app.get("/api/v1/workflows")
    def workflows(u: dict = Depends(user)) -> list:
        rows = store().all("""SELECT v.id, v.sha256, v.created_at, w.name, v.ir_json FROM workflow_version v
                              JOIN workflow w ON w.id=v.workflow_id WHERE w.workspace_id=? ORDER BY v.created_at DESC""",
                           u["ws"])
        out = []
        for r in rows:
            ir = json.loads(r["ir_json"])
            out.append({"version": r["id"], "name": r["name"], "sha256": r["sha256"], "created_at": r["created_at"],
                        "order": ir["order"], "bounds": ir["bounds"], "limits": ir["limits"],
                        "nodes": {k: {"kind": v["kind"], "preds": v["preds"], "when": v.get("when")}
                                  for k, v in ir["nodes"].items()}})
        return out

    @app.get("/api/v1/templates")
    def templates(u: dict = Depends(user)) -> dict:
        return {t: json.loads(service.template_text(t)) for t in service.TEMPLATES}

    @app.post("/api/v1/validate")
    async def validate_doc(request: Request, u: dict = Depends(user)) -> dict:
        res = compile_workflow(await request.body())
        if not res.ok:
            raise HTTPException(422, {"code": "INVALID_GRAPH", "message": "workflow did not compile",
                                      "details": [d.as_dict() for d in res.diagnostics]})
        return {"ok": True, "source_sha256": res.source_digest, "ir": res.ir}

    @app.post("/api/v1/versions", status_code=201)
    async def publish_version(request: Request, u: dict = Depends(user)) -> dict:
        need(u, "operator")
        res = compile_workflow(await request.body())
        if not res.ok:
            raise HTTPException(422, {"code": "INVALID_GRAPH", "message": "workflow did not compile",
                                      "details": [d.as_dict() for d in res.diagnostics]})
        vid, created = store().publish_version(u["ws"], u["id"], res.canonical, res.ir, res.source_digest)
        store().audit(u["id"], u["ws"], "version.published", {"version": vid, "created": created})
        return {"version": vid, "created": created, "sha256": res.source_digest}

    @app.get("/api/v1/versions/{a}/diff/{b}")
    def diff(a: str, b: str, u: dict = Depends(user)) -> dict:
        try:
            return service.version_diff(store(), u["ws"], a, b)
        except KeyError as exc:
            raise error(404, "NOT_FOUND", str(exc)) from None

    @app.get("/api/v1/drafts")
    def drafts(u: dict = Depends(user)) -> list:
        return store().drafts(u["ws"])

    @app.get("/api/v1/drafts/{name}")
    def get_draft(name: str, u: dict = Depends(user)) -> dict:
        d = store().draft(u["ws"], name)
        if d is None:
            raise error(404, "NOT_FOUND", "no such draft")
        return {"name": d["name"], "revision": d["revision"], "body": d["body"], "updated_by": d["updated_by"]}

    @app.put("/api/v1/drafts/{name}")
    async def put_draft(name: str, request: Request, u: dict = Depends(user),
                        if_match: str = Header(default="")) -> dict:
        need(u, "operator")
        body = await json_body(request)
        text = body.get("body", "")
        if not isinstance(text, str) or len(text) > 200_000:
            raise error(400, "BAD_INPUT", "body must be a string under 200 KB")
        try:
            expected = int(if_match) if if_match else None
        except ValueError:
            raise error(400, "BAD_INPUT", "If-Match must be the draft revision number") from None
        try:
            return store().save_draft(u["ws"], name[:60], text, u["id"], expected)
        except DraftConflict as exc:
            raise error(409, "REVISION_CONFLICT", str(exc)) from None

    # ----- inputs ---------------------------------------------------------------------------------
    @app.get("/api/v1/notes")
    def notes(u: dict = Depends(user)) -> list:
        return [dict(r) for r in store().all("SELECT id, title, size, sha256, media_type, created_at FROM artifact "
                                             "WHERE workspace_id=? AND classification='input' AND revoked_at IS NULL "
                                             "ORDER BY created_at", u["ws"])]

    @app.post("/api/v1/notes", status_code=201)
    async def upload_note(request: Request, u: dict = Depends(user)) -> dict:
        need(u, "operator")
        body = await json_body(request)
        name, text = str(body.get("name", "note.md"))[:80], body.get("text", "")
        if not isinstance(text, str) or not text.strip():
            raise error(400, "BAD_INPUT", "text must be a non-empty string")
        try:
            return {"ids": service.import_notes(store(), u["ws"], [(name, text)])}
        except ValueError as exc:
            raise error(413, "TOO_LARGE", str(exc)) from None

    @app.post("/api/v1/notes/sample", status_code=201)
    def sample_notes(set: str = "notes", u: dict = Depends(user)) -> dict:
        need(u, "operator")
        try:
            return {"ids": service.import_notes(store(), u["ws"], service.fixture_set(set))}
        except KeyError as exc:
            raise error(404, "NOT_FOUND", str(exc)) from None

    @app.get("/api/v1/artifacts/{aid}", response_class=PlainTextResponse)
    def artifact(aid: str, u: dict = Depends(user)) -> str:
        try:
            return store().read_artifact(u["ws"], aid).decode()
        except KeyError:
            raise error(404, "NOT_FOUND", "no such artifact") from None

    # ----- runs -----------------------------------------------------------------------------------
    @app.post("/api/v1/versions/{vid}/runs", status_code=202)
    async def start(vid: str, request: Request, u: dict = Depends(user),
                    idempotency_key: str = Header(default="")) -> dict:
        need(u, "operator")
        body = await json_body(request)
        s = store()
        if idempotency_key:
            prior = s.one("SELECT * FROM idempotency WHERE workspace_id=? AND route=? AND key=?",
                          u["ws"], "start_run", idempotency_key)
            if prior:
                if prior["request_digest"] != digest({"v": vid, "b": body}):
                    raise error(409, "IDEMPOTENCY_MISMATCH", "this key was used with a different request")
                return json.loads(prior["response_json"])
        profile = body.get("model", "scripted")
        try:
            model = make_model(profile)
        except ModelUnsupported as exc:
            raise error(503, "MODEL_UNAVAILABLE", str(exc)) from None
        try:
            rid = Engine(s, model).start_run(u["ws"], vid, {"goal": body.get("goal", ""),
                                                             "notes": body.get("notes", [])}, u["id"], profile)
        except KeyError as exc:
            raise error(404, "NOT_FOUND", str(exc)) from None
        except ValueError as exc:
            raise error(400, "BAD_INPUT", str(exc)) from None
        except OverflowError as exc:
            raise error(429, "QUOTA", str(exc)) from None
        resp = {"run": rid, "state": "QUEUED"}
        if idempotency_key:
            with s.tx() as c:
                c.execute("INSERT INTO idempotency VALUES(?,?,?,?,?,?)",
                          (u["ws"], "start_run", idempotency_key, digest({"v": vid, "b": body}), json.dumps(resp),
                           time.time()))
        drive(rid, lambda st: Engine(st, make_model(profile)).run(rid))
        return resp

    @app.get("/api/v1/runs")
    def runs(u: dict = Depends(user), limit: int = 50) -> list:
        return service.list_runs(store(), u["ws"], max(1, min(limit, 200)))

    @app.get("/api/v1/runs/{rid}")
    def run(rid: str, u: dict = Depends(user)) -> dict:
        own_run(u, rid)
        return service.run_summary(store(), rid)

    @app.get("/api/v1/runs/{rid}/events")
    def events(rid: str, after: int = 0, u: dict = Depends(user)) -> list:
        own_run(u, rid)
        return [{"seq": e["seq"], "kind": e["kind"], "ts": e["ts"], "node": e["node"],
                 "payload": json.loads(e["payload_json"])} for e in store().events(rid, after)]

    @app.get("/api/v1/runs/{rid}/stream")
    async def stream(rid: str, request: Request, after: int = 0, u: dict = Depends(user),
                     last_event_id: str = Header(default=""), max_seconds: float = 25.0) -> StreamingResponse:
        """Server-sent events. Reconnect with Last-Event-ID to get exactly the missed range."""
        own_run(u, rid)
        start_after = int(last_event_id) if last_event_id.isdigit() else after
        budget = max(0.5, min(max_seconds, 60.0))

        async def gen():
            s = Store(home)
            sent, t0 = start_after, time.monotonic()
            try:
                yield "retry: 2000\n\n"
                while time.monotonic() - t0 < budget:
                    rows = s.events(rid, sent)
                    for e in rows:
                        sent = e["seq"]
                        data = json.dumps({"seq": e["seq"], "kind": e["kind"], "ts": e["ts"], "node": e["node"],
                                           "payload": json.loads(e["payload_json"])})
                        yield f"id: {e['seq']}\nevent: journal\ndata: {data}\n\n"
                    state = s.one("SELECT state FROM run WHERE id=?", rid)["state"]
                    if state in TERMINAL_RUN and not rows:
                        yield f"event: end\ndata: {json.dumps({'state': state})}\n\n"
                        return
                    if await request.is_disconnected():
                        return
                    await asyncio.sleep(0.3)
                yield ": idle, reconnect with Last-Event-ID\n\n"
            finally:
                s.close()
        return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})

    @app.post("/api/v1/runs/{rid}/cancel", status_code=202)
    def cancel(rid: str, u: dict = Depends(user)) -> dict:
        need(u, "operator")
        own_run(u, rid)
        Engine(store(), make_model("scripted")).cancel(rid, u["id"])
        return {"run": rid, "state": store().one("SELECT state FROM run WHERE id=?", rid)["state"]}

    @app.post("/api/v1/runs/{rid}/pause", status_code=202)
    def pause(rid: str, u: dict = Depends(user)) -> dict:
        need(u, "operator")
        own_run(u, rid)
        try:
            Engine(store(), make_model("scripted")).pause(rid, u["id"])
        except ValueError as exc:
            raise error(409, "BAD_STATE", str(exc)) from None
        return {"run": rid, "state": "PAUSED"}

    @app.post("/api/v1/runs/{rid}/resume", status_code=202)
    def resume(rid: str, u: dict = Depends(user)) -> dict:
        need(u, "operator")
        row = own_run(u, rid)
        if row["state"] != "PAUSED":
            raise error(409, "BAD_STATE", f"only a PAUSED run can be resumed; this one is {row['state']}")
        drive(rid, lambda st: engine_for(st, rid).resume(rid, u["id"]))
        return {"run": rid, "state": "RESUMING"}

    @app.post("/api/v1/runs/{rid}/fork", status_code=202)
    async def fork(rid: str, request: Request, u: dict = Depends(user)) -> dict:
        need(u, "operator")
        own_run(u, rid)
        body = await json_body(request)
        try:
            new = engine_for(store(), rid).fork(rid, str(body.get("at", "")), u["id"], body.get("model"))
        except (ValueError, KeyError) as exc:
            raise error(409, "NOT_FORKABLE", str(exc)) from None
        except OverflowError as exc:
            raise error(429, "QUOTA", str(exc)) from None
        drive(new, lambda st: engine_for(st, new).run(new))
        return {"run": new, "forked_from": rid, "at": body.get("at")}

    @app.post("/api/v1/runs/{rid}/replay")
    def replay(rid: str, u: dict = Depends(user)) -> dict:
        own_run(u, rid)
        try:
            return service.replay(store(), rid)
        except ValueError as exc:
            raise error(409, "NOT_REPLAYABLE", str(exc)) from None

    @app.get("/api/v1/runs/{rid}/verify")
    def verify(rid: str, u: dict = Depends(user)) -> dict:
        own_run(u, rid)
        ok, msg = store().verify_chain(rid)
        return {"ok": ok, "detail": msg, "projection": verify_projection(store(), rid)}

    @app.get("/api/v1/runs/{rid}/trace")
    def trace(rid: str, u: dict = Depends(user)) -> list:
        own_run(u, rid)
        return service.trace(store(), rid)

    @app.get("/api/v1/runs/{rid}/export")
    def export(rid: str, u: dict = Depends(user)) -> Response:
        own_run(u, rid)
        from agentfoundry.portability import export_run
        data = export_run(store(), u["ws"], rid)
        store().audit(u["id"], u["ws"], "run.exported", {"run": rid})
        return Response(data, media_type="application/zip",
                        headers={"Content-Disposition": f'attachment; filename="{rid}-evidence.zip"'})

    @app.post("/api/v1/runs/{rid}/remember", status_code=201)
    def remember(rid: str, u: dict = Depends(user)) -> dict:
        need(u, "operator")
        own_run(u, rid)
        try:
            return {"memory": service.remember_run(store(), u["ws"], u["id"], rid)}
        except ValueError as exc:
            raise error(409, "NOT_REMEMBERABLE", str(exc)) from None

    @app.get("/api/v1/runs/{rid}/report", response_class=PlainTextResponse)
    def report(rid: str, u: dict = Depends(user)) -> str:
        own_run(u, rid)
        rec = store().one("SELECT rc.* FROM receipt rc JOIN action ac ON ac.id=rc.action_id WHERE ac.run_id=?", rid)
        if rec is None:
            raise error(404, "NOT_FOUND", "nothing published for this run")
        return (store().home / rec["storage_key"]).read_text()

    # ----- approvals ------------------------------------------------------------------------------
    @app.get("/api/v1/approvals")
    def approvals(u: dict = Depends(user)) -> list:
        return service.pending_approvals(store(), u["ws"])

    @app.post("/api/v1/approvals/{aid}/decision")
    async def decision(aid: str, request: Request, u: dict = Depends(user)) -> dict:
        body = await json_body(request)
        try:
            res = broker.decide(store(), aid, u["id"], body.get("intent_digest", ""), body.get("decision", ""),
                                time.time(), body.get("reason", ""))
        except broker.ApprovalError as exc:
            raise error(exc.status, exc.code, str(exc)) from None
        rid = res["run_id"]
        store().audit(u["id"], u["ws"], "approval.decided", {"approval": aid, "decision": body.get("decision")})
        drive(rid, lambda st: engine_for(st, rid).after_decision(rid))
        return res

    # ----- memory and tools -----------------------------------------------------------------------
    @app.get("/api/v1/memory")
    def memory(q: str = "", u: dict = Depends(user)) -> list:
        return store().memory_search(u["ws"], q, 10) if q else store().memory_list(u["ws"])

    @app.post("/api/v1/memory", status_code=201)
    async def memory_save(request: Request, u: dict = Depends(user)) -> dict:
        body = await json_body(request)
        ttl = body.get("ttl_days")
        if ttl is not None and (not isinstance(ttl, int) or not 1 <= ttl <= 3650):
            raise error(400, "BAD_INPUT", "ttl_days must be a whole number of days from 1 to 3650")
        try:
            mid = store().memory_save(u["ws"], u["id"], str(body.get("title", ""))[:120],
                                      str(body.get("content", "")), f"user:{u['name']}", ttl_days=ttl)
        except PermissionError as exc:
            raise error(403, "FORBIDDEN", str(exc)) from None
        except ValueError as exc:
            raise error(400, "BAD_INPUT", str(exc)) from None
        return {"id": mid}

    @app.delete("/api/v1/memory/{mid}")
    def memory_delete(mid: str, u: dict = Depends(user)) -> dict:
        try:
            deleted = store().memory_delete(u["ws"], mid, u["id"])
        except PermissionError as exc:
            raise error(403, "FORBIDDEN", str(exc)) from None
        if not deleted:
            raise error(404, "NOT_FOUND", "no such memory item")
        return {"deleted": mid}

    @app.get("/api/v1/tools")
    def tools(u: dict = Depends(user)) -> dict:
        from agentfoundry.tools import REGISTRY
        stats = {(r["tool_id"], r["decision"]): r["n"] for r in store().all(
            "SELECT tc.tool_id, tc.decision, COUNT(*) AS n FROM tool_call tc JOIN run r ON r.id=tc.run_id "
            "WHERE r.workspace_id=? GROUP BY tc.tool_id, tc.decision", u["ws"])}
        return {"tools": [spec.as_dict() | {"allowed_calls": stats.get((t, "allowed"), 0),
                                            "denied_calls": stats.get((t, "denied"), 0)}
                          for t, spec in sorted(REGISTRY.items())]}

    @app.get("/api/v1/tools/mcp")
    def mcp_status(u: dict = Depends(user)) -> dict:
        from agentfoundry.mcp.client import pinned_catalog, probe
        return {"server": "agentfoundry bundled MCP server (stdio)", "pinned": pinned_catalog(), "probe": probe()}

    # ----- evaluation -----------------------------------------------------------------------------
    @app.get("/api/v1/evaluations")
    def evaluations(u: dict = Depends(user)) -> list:
        from agentfoundry.evaluation import history
        return history(store(), u["ws"])

    @app.post("/api/v1/evaluations", status_code=201)
    async def run_eval(request: Request, u: dict = Depends(user)) -> dict:
        need(u, "operator")
        body = await json_body(request)
        if body.get("split", "dev") != "dev":
            raise error(403, "HOLDOUT_CLI_ONLY", "the frozen holdout is scored from the CLI only, on purpose")
        limit = body.get("limit")
        if limit is not None and (not isinstance(limit, int) or limit < 1):
            raise error(400, "BAD_INPUT", "limit must be a positive whole number")
        from agentfoundry.evaluation import evaluate
        res = evaluate(store(), u["ws"], u["id"], "scripted", "dev", limit=limit)
        return {k: v for k, v in res.items() if k != "rows"}

    # ----- administration -------------------------------------------------------------------------
    @app.get("/api/v1/admin/members")
    def members(u: dict = Depends(user)) -> list:
        need(u, "admin")
        return store().members(u["ws"])

    @app.post("/api/v1/admin/members", status_code=201)
    async def add_member(request: Request, u: dict = Depends(user)) -> dict:
        need(u, "admin")
        body = await json_body(request)
        roles = [r for r in body.get("roles", []) if r in ROLES]
        name = str(body.get("name", ""))
        if not name or len(name) > 40 or not roles or not name.replace("-", "").replace("_", "").isalnum():
            raise error(400, "BAD_INPUT", "give a name (letters, digits, - or _) and at least one known role")
        kind = "model" if body.get("kind") == "model" else "human"
        s = store()
        existing = s.one("SELECT id FROM user WHERE name=?", name)
        if existing:
            for r in roles:
                s.grant_role(u["ws"], existing["id"], r, u["id"])
            return {"id": existing["id"], "roles": sorted(s.roles(u["ws"], existing["id"]))}
        uid, token = s.add_user(u["ws"], name, roles, kind)
        s.audit(u["id"], u["ws"], "member.added", {"user": uid, "roles": roles, "kind": kind})
        return {"id": uid, "token": token, "roles": roles, "note": "the token is shown once"}

    @app.delete("/api/v1/admin/members/{uid}/roles/{role}")
    def remove_role(uid: str, role: str, u: dict = Depends(user)) -> dict:
        need(u, "admin")
        try:
            n = store().change_role(u["ws"], uid, role, u["id"])
        except ValueError as exc:
            raise error(409, "LAST_ADMIN", str(exc)) from None
        return {"user": uid, "removed": role, "sessions_revoked": n}

    @app.get("/api/v1/admin/audit")
    def audit(u: dict = Depends(user), limit: int = 100) -> list:
        need(u, "admin")
        return store().audit_log(u["ws"], max(1, min(limit, 500)))

    @app.post("/api/v1/admin/retention")
    async def retention(request: Request, u: dict = Depends(user)) -> dict:
        need(u, "admin")
        body = await json_body(request)
        from agentfoundry.portability import apply_retention
        days = body.get("older_than_days", 30)
        if isinstance(days, bool) or not isinstance(days, (int, float)) or days < 0:
            raise error(400, "BAD_INPUT", "older_than_days must be a number of days")
        return apply_retention(store(), u["ws"], float(days), u["id"], dry_run=bool(body.get("dry_run", True)))

    @app.get("/api/v1/admin/tombstones")
    def tombstones(u: dict = Depends(user)) -> list:
        need(u, "admin")
        return store().tombstones(u["ws"])

    return app
