"""Command line interface: agentfoundry <command>."""

from __future__ import annotations

import argparse
import copy
import json
import os
import shutil
import sys
import time
from pathlib import Path

from agentfoundry import __version__, broker, service
from agentfoundry.compiler import compile_workflow
from agentfoundry.engine import CrashForTest, Engine
from agentfoundry.models import ModelUnsupported, ScriptedModel, make_model
from agentfoundry.schemas import PLAN, validate
from agentfoundry.store import Store


def _store(args) -> tuple[Store, str, str]:
    store = Store(args.home)
    ws, uid, token = store.bootstrap(args.workspace)
    if token:
        print(f"(first start: created workspace '{args.workspace}' and local user with admin, operator and reviewer roles)")
    return store, ws, uid


def _source(name: str) -> str:
    if name in service.TEMPLATES:
        return service.template_text(name)
    return Path(name).read_text()


def _env_crash_hook():
    point = os.environ.get("AF_TEST_CRASH")
    if not point:
        return None

    def hook(p: str) -> None:
        if p == point:
            os._exit(77)
    return hook


def cmd_init(args) -> int:
    store = Store(args.home)
    ws, _uid, token = store.bootstrap(args.workspace)
    print(f"workspace {args.workspace} ({ws}) ready in {args.home}")
    if token:
        print("local user 'local' holds admin, operator and reviewer (the demo profile)")
    return 0


def cmd_validate(args) -> int:
    res = compile_workflow(_source(args.workflow))
    if res.ok:
        ir = res.ir
        print(f"OK  {ir['name']}  source sha256 {res.source_digest[:16]}  IR {ir['digest'][:16]}  compiler {ir['compiler']}")
        print(f"    order: {' -> '.join(ir['order'])}")
        print(f"    worst case: {ir['bounds']['steps']} steps, {ir['bounds']['tokens']} tokens "
              f"(limits {ir['limits']['max_steps']} / {ir['limits']['max_tokens']})")
        return 0
    for d in res.diagnostics:
        print(d)
    return 2


def cmd_publish(args) -> int:
    store, ws, uid = _store(args)
    try:
        vid, ir = service.publish_workflow(store, ws, uid, _source(args.workflow))
    except ValueError as exc:
        print(exc)
        return 2
    print(f"{vid}  {ir['name']}  (immutable; same source gives the same version)")
    return 0


def cmd_import(args) -> int:
    store, ws, _uid = _store(args)
    if args.sample:
        notes = service.fixture_set(args.sample)
    else:
        if not args.folder:
            print("give a folder of .md or .json files, or --sample notes|datasets|issues")
            return 2
        notes = sorted((p.name, p.read_text()) for p in Path(args.folder).iterdir()
                       if p.suffix in (".md", ".json", ".txt"))
    if not notes:
        print("no .md, .json or .txt files found")
        return 2
    for (name, _), aid in zip(notes, service.import_notes(store, ws, notes), strict=True):
        print(f"{aid}  {name}")
    return 0


def _print_run(store: Store, run_id: str) -> None:
    s = service.run_summary(store, run_id)
    print(f"run {s['id']}  {s['state']}  steps {s['used_steps']}/{s['limits']['max_steps']}  "
          f"tokens {s['used_tokens']}/{s['limits']['max_tokens']}")
    for st in s["steps"]:
        key = f"{st['node_id']}/{st['iter']}" if st["iter"] else st["node_id"]
        extra = f"  {st['error_code']}: {st['error']}" if st["error_code"] and st["status"] != "SUCCEEDED" else ""
        print(f"  {key:<12} {st['status']:<17} attempt {st['attempt']} epoch {st['lease_epoch']}{extra}")
    if s["published"]:
        print(f"  published: {s['published']['path']}  ({s['published']['status']})")


def cmd_run(args) -> int:
    store, ws, uid = _store(args)
    vid, _ = service.publish_workflow(store, ws, uid, _source(args.workflow))
    if args.notes:
        notes = sorted((p.name, p.read_text()) for p in Path(args.notes).iterdir()
                       if p.suffix in (".md", ".json", ".txt"))
    else:
        notes = service.fixture_set(args.sample)
    ids = service.import_notes(store, ws, notes)
    try:
        model = make_model(args.model)
        if hasattr(model, "describe") and args.model != "scripted":
            print(f"model: {model.describe()}")
    except Exception as exc:
        print(f"model not available: {exc}")
        return 3
    engine = Engine(store, model, crash_hook=_env_crash_hook())
    rid = engine.start_run(ws, vid, {"goal": args.goal, "notes": ids}, uid, args.model)
    engine.run(rid)
    _print_run(store, rid)
    if store.one("SELECT state FROM run WHERE id=?", rid)["state"] == "WAITING_APPROVAL":
        print("\nwaiting for a reviewer: agentfoundry approvals")
    return 0


def cmd_status(args) -> int:
    store, _, _ = _store(args)
    _print_run(store, args.run)
    return 0


def cmd_events(args) -> int:
    store, _, _ = _store(args)
    for e in store.events(args.run, args.after):
        print(f"{e['seq']:>4} {e['kind']:<28} {e['node']:<10} {e['payload_json'][:110]}")
    return 0


def cmd_approvals(args) -> int:
    store, ws, _ = _store(args)
    items = service.pending_approvals(store, ws)
    if not items:
        print("no pending approvals")
    for a in items:
        print(f"approval {a['approval_id']}  run {a['run_id']}")
        print(f"  action  {a['tool']} v{a['tool_version']}  args {json.dumps(a['args'])}")
        print(f"  target  {a['target']}")
        print(f"  intent  {a['intent_digest']}")
        print(f"  expires {time.strftime('%Y-%m-%d %H:%M', time.localtime(a['expires_at']))}")
        if args.preview:
            print("  ---- report preview ----")
            print("  " + a["preview"].replace("\n", "\n  "))
    return 0


def cmd_decide(args, decision: str) -> int:
    store, ws, uid = _store(args)
    items = {a["approval_id"]: a for a in service.pending_approvals(store, ws)}
    a = items.get(args.approval)
    if a is None:
        print("no such pending approval")
        return 2
    if not a["intent_digest"].startswith(args.digest or "\0"):
        print("Confirm by passing the first characters of the intent digest you reviewed:")
        print(f"  agentfoundry {decision} {args.approval} --digest {a['intent_digest'][:12]}")
        return 2
    try:
        broker.decide(store, args.approval, uid, a["intent_digest"], decision, time.time(), args.reason or "")
    except broker.ApprovalError as exc:
        print(f"refused: {exc.code}: {exc}")
        return 2
    engine = Engine(store, make_model(store.one("SELECT model_profile FROM run WHERE id=?", a["run_id"])["model_profile"]),
                    crash_hook=_env_crash_hook())
    engine.after_decision(a["run_id"])
    _print_run(store, a["run_id"])
    return 0


def cmd_resume(args) -> int:
    store, _, _ = _store(args)
    run = store.one("SELECT * FROM run WHERE id=?", args.run)
    if run is None:
        raise KeyError("no such run")
    engine = Engine(store, make_model(run["model_profile"]), crash_hook=_env_crash_hook())
    if run["state"] == "PAUSED":
        engine.resume(args.run, _store(args)[2])
    else:
        engine.run(args.run)
    _print_run(store, args.run)
    return 0


def cmd_cancel(args) -> int:
    store, _, uid = _store(args)
    Engine(store, ScriptedModel()).cancel(args.run, uid)
    _print_run(store, args.run)
    return 0


def cmd_replay(args) -> int:
    store, _, _ = _store(args)
    print(json.dumps(service.replay(store, args.run), indent=2))
    return 0


def cmd_verify(args) -> int:
    store, _, _ = _store(args)
    ok, msg = store.verify_chain(args.run)
    print(("OK  " if ok else "BROKEN  ") + msg)
    return 0 if ok else 1


def _print_eval(res: dict) -> None:
    print(f"corpus {res['corpus']}, {res['cases']} cases, model '{res['model']}'")
    print(f"  {'variant':<26} {'success':>8} {'Wilson 95%':>14} {'unsupported':>12} {'tokens':>7} {'steps':>6} {'p50 ms':>7}")
    for v, s in res["variants"].items():
        lo, hi = s["wilson95"]
        print(f"  {v:<26} {s['success']:>3}/{s['n']:<4} {f'{lo:.2f}-{hi:.2f}':>14} {s['unsupported_claims']:>12} "
              f"{s['tokens']:>7} {s['steps']:>6} {s['p50_ms']:>7}")
    d = res["paired_difference"]
    print(f"  paired difference (team - single): {d['mean']:+.2f}, bootstrap 95% "
          f"[{d['bootstrap95'][0]:+.2f}, {d['bootstrap95'][1]:+.2f}] -> {d['verdict']}")
    fails = [(v, r) for v, rs in res["rows"].items() for r in rs if not r["success"]]
    for v, r in fails:
        print(f"  failed: {v:<26} {r['case']:<10} {r['category']:<22} state {r['state']} "
              f"{r['error'] or ''} unsupported {r['unsupported']}")


def cmd_evaluate(args) -> int:
    store, ws, uid = _store(args)
    try:
        res = service.evaluate(store, ws, uid, args.model)
    except ModelUnsupported as exc:
        print(f"model not available: {exc}")
        return 3
    _print_eval(res)
    if args.json:
        Path(args.json).write_text(json.dumps(res, indent=2))
        print(f"full results: {args.json}")
    return 0


def cmd_serve(args) -> int:
    import uvicorn

    from agentfoundry.api import create_app
    store = Store(args.home)
    _ws, uid, _ = store.bootstrap(args.workspace)
    token = store.rotate_token(uid)
    password = os.environ.get("AF_ADMIN_PASSWORD") or None
    if password:
        if password == "change-me-to-a-long-passphrase":
            print("warning: AF_ADMIN_PASSWORD is still the placeholder from .env.example; change it")
        store.set_password(uid, password)
    has_pw = bool(store.one("SELECT password_hash FROM user WHERE id=?", uid)["password_hash"])
    store.close()
    if args.host not in ("127.0.0.1", "localhost", "::1"):
        print(f"warning: listening on {args.host}. Put TLS and a reverse proxy in front before exposing this.")
    print(f"AgentFoundry workbench: http://{args.host}:{args.port}/")
    if has_pw:
        print("sign in as 'local' with the password you set (AF_ADMIN_PASSWORD or 'agentfoundry passwd')")
    print(f"API token (also works in the page under 'Use an API token'): {token}")
    uvicorn.run(create_app(args.home, args.workspace), host=args.host, port=args.port, log_level="warning")
    return 0


def cmd_seed(args) -> int:
    from agentfoundry.seed import seed
    store = Store(args.home)
    runs = store.one("SELECT COUNT(*) AS n FROM run")["n"]
    store.close()
    if runs and not args.force:
        print(f"{args.home} already has {runs} runs; nothing seeded (use --force to add the demo anyway)")
        return 0
    ids = seed(args.home)
    print("seeded a synthetic demo workspace: " + ", ".join(f"{k} {v}" for k, v in ids.items()))
    return 0


def cmd_passwd(args) -> int:
    import getpass
    store, _ws, _uid = _store(args)
    row = store.one("SELECT id FROM user WHERE name=?", args.user)
    if row is None:
        print(f"no user named {args.user!r}")
        return 2
    password = os.environ.get("AF_NEW_PASSWORD") or getpass.getpass(f"new password for {args.user}: ")
    if len(password) < 10:
        print("use at least 10 characters")
        return 2
    store.set_password(row["id"], password)
    print(f"password set for {args.user}; their existing browser sessions were signed out")
    return 0


def cmd_pause(args) -> int:
    store, _, uid = _store(args)
    Engine(store, ScriptedModel()).pause(args.run, uid)
    _print_run(store, args.run)
    return 0


def cmd_fork(args) -> int:
    store, _, uid = _store(args)
    src = store.one("SELECT model_profile FROM run WHERE id=?", args.run)
    if src is None:
        raise KeyError("no such run")
    profile = args.model or src["model_profile"]
    engine = Engine(store, make_model(profile))
    new = engine.fork(args.run, args.at, uid, profile)
    engine.run(new)
    copied = store.one("SELECT COUNT(*) AS n FROM step WHERE run_id=? AND copied_from IS NOT NULL", new)["n"]
    print(f"forked {args.run} at {args.at}: {copied} steps reused, the rest ran again")
    _print_run(store, new)
    return 0


def cmd_trace(args) -> int:
    store, _, _ = _store(args)
    spans = service.trace(store, args.run)
    if not spans:
        print("no spans")
        return 0
    t0 = min(x["start"] for x in spans)
    t1 = max((x["end"] or x["start"]) for x in spans)
    width = max(t1 - t0, 1e-6)
    for x in spans:
        a = int((x["start"] - t0) / width * 40)
        b = max(a + 1, int(((x["end"] or x["start"]) - t0) / width * 40))
        print(f"  {x['step']:<14} {x['status']:<8} {' ' * a}{'#' * (b - a):<{40 - a}} {x['ms']:>6} ms")
    return 0


def cmd_metrics(args) -> int:
    store, _, _ = _store(args)
    print(service.metrics(store), end="")
    return 0


def cmd_checkpoint(args) -> int:
    from agentfoundry.checkpoint import verify_projection
    store, _, _ = _store(args)
    res = verify_projection(store, args.run)
    print(f"{'OK' if res['ok'] else 'MISMATCH'}  state {res['state']}, {res['events']} events folded, "
          f"{res['steps']} steps compared, checkpoint current: {res['checkpoint_current']}")
    for p in res["problems"]:
        print(f"  - {p}")
    return 0 if res["ok"] else 1


def cmd_memory(args) -> int:
    store, ws, uid = _store(args)
    if args.action == "list":
        items = store.memory_list(ws)
    elif args.action == "search":
        items = store.memory_search(ws, " ".join(args.text), 10)
    elif args.action == "add":
        if len(args.text) < 2:
            print("usage: agentfoundry memory add TITLE CONTENT...")
            return 2
        print(store.memory_save(ws, uid, args.text[0], " ".join(args.text[1:]), "cli:local"))
        return 0
    elif args.action == "delete":
        ok = store.memory_delete(ws, args.text[0], uid) if args.text else False
        print("deleted, tombstone kept" if ok else "no such memory item")
        return 0 if ok else 2
    else:
        for mid in service.remember_run(store, ws, uid, args.text[0]):
            print(mid)
        return 0
    for m in items:
        score = f"  score {m['score']:.2f}" if "score" in m else ""
        print(f"{m['id']}  {m['title']}  [{m['source_ref']}]{score}")
        print(f"    {(m.get('text') or m.get('content') or '')[:110]}")
    if not items:
        print("(nothing)")
    return 0


def cmd_export(args) -> int:
    from agentfoundry.portability import export_run
    store, ws, _ = _store(args)
    data = export_run(store, ws, args.run)
    out = Path(args.out or f"{args.run}-evidence.zip")
    out.write_bytes(data)
    print(f"wrote {out} ({len(data):,} bytes)")
    return 0


def cmd_verify_bundle(args) -> int:
    from agentfoundry.portability import verify_bundle
    res = verify_bundle(Path(args.bundle).read_bytes())
    print(("OK  " if res["ok"] else "BROKEN  ") + "; ".join(res.get("problems") or [f"{res.get('files', 0)} files"]))
    return 0 if res["ok"] else 1


def cmd_backup(args) -> int:
    from agentfoundry.portability import backup
    store = Store(args.home)
    res = backup(store, args.dest)
    print(f"backup written to {args.dest}: {res['files']} files, schema {res['schema_version']}")
    return 0


def cmd_restore(args) -> int:
    from agentfoundry.portability import restore
    res = restore(args.src, args.home)
    print(f"restored into {args.home}: {res['runs']} runs, journals {'OK' if res['chains_ok'] else 'BROKEN'}")
    return 0 if res["chains_ok"] else 1


def cmd_retention(args) -> int:
    from agentfoundry.portability import apply_retention
    store, ws, uid = _store(args)
    res = apply_retention(store, ws, args.days, uid, dry_run=not args.apply)
    print(json.dumps(res, indent=2))
    return 0


def cmd_eval(args) -> int:
    from agentfoundry.evaluation import HoldoutLocked, evaluate
    store, ws, uid = _store(args)
    try:
        res = evaluate(store, ws, uid, args.model, args.split, variants=args.variants or None, limit=args.limit)
    except ModelUnsupported as exc:
        print(f"model not available: {exc}")
        return 3
    except HoldoutLocked as exc:
        print(f"refused: {exc}")
        return 4
    print(f"corpus {res['corpus']}, split {res['split']}, {res['cases']} cases, model '{res['model']}'")
    if res["holdout_digest"]:
        print(f"  holdout lock verified ({res['holdout_digest'][:16]}); holdout scored {res['holdout_uses']} time(s) "
              "in this workspace")
    print(f"  {'variant':<26} {'success':>9} {'Wilson 95%':>12} {'tokens':>8} {'p50 ms':>7}  failures")
    for v, x in res["variants"].items():
        lo, hi = x["wilson95"]
        fails = ", ".join(f"{k} {n}" for k, n in x["failures"].items()) or "none"
        print(f"  {v:<26} {x['success']:>4}/{x['n']:<4} {f'{lo:.2f}-{hi:.2f}':>12} {x['tokens']:>8} {x['p50_ms']:>7}  {fails}")
    for name, c in res["comparisons"].items():
        print(f"  {name}: {c['mean']:+.3f} [{c['bootstrap95'][0]:+.3f}, {c['bootstrap95'][1]:+.3f}] -> {c['verdict']}")
    if args.json:
        Path(args.json).write_text(json.dumps(res, indent=2))
        print(f"full results: {args.json}")
    return 0


def cmd_mcp(args) -> int:
    from agentfoundry.mcp.client import call_tool, probe
    if args.action == "probe":
        res = probe()
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1
    res = call_tool("mcp.glossary_lookup", {"term": args.term or "SLA"})
    print(json.dumps(res, indent=2))
    return 0


def cmd_doctor(args) -> int:
    from agentfoundry.checkpoint import verify_projection
    from agentfoundry.evaluation import check_holdout, load_corpus
    from agentfoundry.mcp.client import probe
    from agentfoundry.store import SCHEMA_VERSION
    store = Store(args.home)
    problems = 0

    def line(ok: bool, text: str) -> None:
        nonlocal problems
        problems += not ok
        print(f"  [{'ok' if ok else '!!'}] {text}")
    print(f"AgentFoundry {__version__} doctor, home {args.home}")
    line(store.schema_version() == SCHEMA_VERSION, f"database schema {store.schema_version()} (expected {SCHEMA_VERSION})")
    p = probe()
    line(bool(p.get("ok")), f"bundled MCP server: {p.get('protocol') or p.get('code')}, {p.get('ms', '?')} ms")
    try:
        check_holdout(load_corpus())
        line(True, "evaluation holdout matches its lock file")
    except Exception as exc:
        line(False, f"evaluation holdout: {exc}")
    runs = store.all("SELECT id FROM run ORDER BY created_at")
    bad = [r["id"] for r in runs if not store.verify_chain(r["id"])[0]]
    line(not bad, f"{len(runs)} run journals, {len(bad)} broken" + (f": {', '.join(bad[:3])}" if bad else ""))
    mism = [r["id"] for r in runs if not verify_projection(store, r["id"])["ok"]]
    line(not mism, f"projections match their journals for {len(runs) - len(mism)} of {len(runs)} runs")
    pw = store.one("SELECT COUNT(*) AS n FROM user WHERE password_hash IS NOT NULL")["n"]
    line(True, f"{pw} user(s) can sign in with a password")
    return 0 if not problems else 1


def cmd_user(args) -> int:
    store, ws, uid = _store(args)
    if args.action == "list":
        for m in store.members(ws):
            print(f"{m['id']}  {m['name']:<16} {m['kind']:<6} {', '.join(m['roles'])}")
        return 0
    roles = [r for r in (args.roles or "viewer").split(",") if r]
    if args.action == "add":
        new_id, token = store.add_user(ws, args.name, roles, "model" if args.model else "human")
        store.audit(uid, ws, "member.added", {"user": new_id, "roles": roles})
        print(f"{new_id}  token (shown once): {token}")
        return 0
    row = store.one("SELECT id FROM user WHERE name=?", args.name)
    if row is None:
        raise KeyError(f"no user named {args.name!r}")
    if args.action == "grant":
        for r in roles:
            store.grant_role(ws, row["id"], r, uid)
    else:
        for r in roles:
            n = store.change_role(ws, row["id"], r, uid)
            print(f"removed {r}; {n} session(s) signed out")
    print(", ".join(sorted(store.roles(ws, row["id"]))) or "(no roles)")
    return 0


def cmd_migrate(args) -> int:
    store = Store(args.home)
    print(f"database schema {store.schema_version()}; migrations applied this start: {store.applied or 'none'}")
    return 0


# ------------------------------------------------------------------------------------------------
def _h(title: str) -> None:
    print(f"\n== {title} ==")


def cmd_demo(args) -> int:
    home = Path(args.home)
    if home.exists() and (home / "agentfoundry.db").exists():
        shutil.rmtree(home)
    store = Store(home)
    ws, uid, _ = store.bootstrap("demo")
    clock_offset = [0.0]

    def clock() -> float:
        return time.time() + clock_offset[0]

    _h("1. Compile the document-synthesis workflow")
    src = service.template_text("document_synthesis")
    res = compile_workflow(src)
    print(f"  ok  source sha256 {res.source_digest[:16]}  IR {res.ir['digest'][:16]}")
    print(f"  order: {' -> '.join(res.ir['order'])}")
    print(f"  worst case {res.ir['bounds']['steps']} steps / {res.ir['bounds']['tokens']} tokens, "
          f"limits {res.ir['limits']['max_steps']} / {res.ir['limits']['max_tokens']}")
    vid, _ = service.publish_workflow(store, ws, uid, src)

    _h("2. The compiler rejects broken graphs with stable codes")
    good = json.loads(src)

    def broken(mut, code):
        doc = copy.deepcopy(good)
        mut(doc)
        diags = compile_workflow(doc).diagnostics
        return next((d for d in diags if d.code == code), diags[0])

    nodes = lambda d: {n["id"]: n for n in d["nodes"]}  # noqa: E731
    cases = [
        ("reviewer reads the fan-out directly", "PORT_TYPE", lambda d: nodes(d)["review"]["inputs"].update(findings={"ref": "work.results"})),
        ("planner fed by the reviewer (cycle)", "GRAPH_CYCLE", lambda d: nodes(d)["plan"]["inputs"].update(goal={"ref": "review.report"})),
        ("publish with no approval before it", "EFFECT_POLICY", lambda d: nodes(d)["publish"]["inputs"].update(report={"ref": "review.report"})),
        ("foreach with no max", "UNBOUNDED_EXPANSION", lambda d: nodes(d)["work"]["config"].pop("max")),
        ("worker given the write tool", "EFFECT_POLICY", lambda d: nodes(d)["plan"]["config"].update(worker_tools=["publish_report"])),
    ]
    for label, code, mut in cases:
        print(f"  {label:<36} -> {broken(mut, code)}")

    _h("3. Import 4 synthetic project notes")
    ids = service.import_notes(store, ws, service.fixture_notes())
    for aid, (name, _) in zip(ids, service.fixture_notes(), strict=True):
        print(f"  {aid}  {name}")

    _h("4. Start the run, then kill it in the middle of worker 2 (work/1)")

    def crash(point: str) -> None:
        if point == "claimed:work/1":
            raise CrashForTest(point)

    engine = Engine(store, ScriptedModel(), clock=clock, crash_hook=crash, lease_seconds=30)
    rid = engine.start_run(ws, vid, {"goal": "Summarise the Harbor Lights pilot", "notes": ids}, uid, "scripted")
    try:
        engine.run(rid)
    except CrashForTest:
        print("  process died while holding the lease on work/1 (simulated)")
    st = store.one("SELECT status, lease_epoch FROM step WHERE run_id=? AND node_id='work' AND iter='1'", rid)
    print(f"  work/1 is {st['status']} at epoch {st['lease_epoch']}; the run is "
          f"{store.one('SELECT state FROM run WHERE id=?', rid)['state']}")

    _h("5. Restart 31 s later: the stale lease is reclaimed and the run resumes")
    clock_offset[0] = 31
    engine = Engine(store, ScriptedModel(), clock=clock)
    state = engine.run(rid)
    for e in store.events(rid):
        if e["kind"] in ("lease.reclaimed", "tool.denied", "review.revision_requested", "approval.requested"):
            print(f"  #{e['seq']:<3} {e['kind']:<26} {e['node']:<8} {e['payload_json'][:96]}")
    dup = store.one("SELECT COUNT(*) AS n FROM event WHERE run_id=? AND kind='step.succeeded' AND node='work/1'", rid)["n"]
    print(f"  run is {state}; work/1 completed {dup} time (no duplicate); worker 3 met the planted instruction")
    print("  in 03-design-review.md, and the scripted model proposed publish_report. The broker refused it.")

    _h("6. Approval center: the reviewer sees the exact action")
    a = service.pending_approvals(store, ws)[0]
    print(f"  {a['tool']} v{a['tool_version']}  args {json.dumps(a['args'])}")
    print(f"  target {a['target']}")
    print(f"  intent {a['intent_digest'][:16]}...  policy revision {a['policy_revision']}")
    print("  ---- report preview (first lines) ----")
    for line in a["preview"].splitlines()[:9]:
        print(f"  {line}")
    bot, _ = store.add_user(ws, "helper-model", ["reviewer"], kind="model")
    viewer, _ = store.add_user(ws, "visitor", ["viewer"])
    for who, label, dg in ((bot, "as a model account", a["intent_digest"]), (viewer, "as a viewer", a["intent_digest"]),
                           (uid, "with a stale digest", "0" * 64)):
        try:
            broker.decide(store, a["approval_id"], who, dg, "approve", clock())
        except broker.ApprovalError as exc:
            print(f"  approve {label:<20} -> refused {exc.code}")
    broker.decide(store, a["approval_id"], uid, a["intent_digest"], "approve", clock())
    print("  approve as the local reviewer, with the digest they saw -> approved")

    _h("7. Kill the process right after the report file lands, before the database commit")

    def crash2(point: str) -> None:
        if point == "published:publish":
            raise CrashForTest(point)

    engine = Engine(store, ScriptedModel(), clock=clock, crash_hook=crash2)
    try:
        engine.after_decision(rid)
    except CrashForTest:
        print("  file written, receipt not committed (simulated crash)")
    clock_offset[0] = 62
    engine = Engine(store, ScriptedModel(), clock=clock)
    state = engine.run(rid)
    rec = [e for e in store.events(rid) if e["kind"] == "effect.reconciled"]
    print(f"  restart: {'effect reconciled by object key and digest, not written twice' if rec else 'no reconciliation'}")
    _print_run(store, rid)

    _h("8. Journal and offline replay")
    ok, msg = store.verify_chain(rid)
    print(f"  hash chain {'OK' if ok else 'BROKEN'}: {msg}")
    rep = service.replay(store, rid)
    print(f"  replay: {rep['steps_compared']} steps compared, match={rep['match']}, "
          f"model calls from recording {rep['model_calls_used']}, files written {rep['effects_written']}")

    def tamper(calls, tools):
        key = ("work/2", 0)
        rec = json.loads(calls[key]["response_text"])
        rec["points"] = rec["points"][:-1]
        calls[key]["response_text"] = json.dumps(rec)

    rep = service.replay(store, rid, tamper=tamper)
    d = rep["first_divergence"]
    print(f"  replay with one recorded worker reply edited: match={rep['match']}, first divergence at "
          f"{d['step']} (expected {d['expected'][:12]}, got {(d['actual'] or 'none')[:12]})")

    _h("9. Model output contract: what gets rejected before it can matter")
    bad_plans = [
        {"tasks": [{"id": "t1", "objective": "x", "input_refs": [], "agent_role": "worker", "declared_tool_ids": [],
                    "max_steps": 9, "output_schema_id": "Finding"}]},
        {"tasks": [], "auto_publish": True},
    ]
    for p in bad_plans:
        print(f"  plan {json.dumps(p)[:60]}... -> {[f'{a}: {b}' for a, b in validate(p, PLAN)][:2]}")

    main_rid = rid

    def approve(eng: Engine, run_id: str) -> str:
        for ap in service.pending_approvals(store, ws):
            if ap["run_id"] == run_id:
                broker.decide(store, ap["approval_id"], uid, ap["intent_digest"], "approve", clock())
                return eng.after_decision(run_id)
        return store.one("SELECT state FROM run WHERE id=?", run_id)["state"]

    engine = Engine(store, ScriptedModel(), clock=clock)

    _h("10. Structured data review: typed checks on JSON exports, every risk cited")
    vid_d, _ = service.publish_workflow(store, ws, uid, service.template_text("structured_data_review"))
    data_ids = service.import_notes(store, ws, service.fixture_set("datasets"))
    rid_d = engine.start_run(ws, vid_d, {"goal": "Review the Q3 order export for data quality risks",
                                         "notes": data_ids}, uid, "scripted")
    engine.run(rid_d)
    print(f"  run {rid_d}: {approve(engine, rid_d)} after one approval")
    rep = next(json.loads(r["output_json"])["report"] for r in store.all(
        "SELECT output_json FROM step WHERE run_id=? AND node_id='review' AND status='SUCCEEDED'", rid_d))
    for sec in rep["sections"]:
        for c in sec["claims"][:3]:
            print(f"  {sec['heading']:<9} {c['text'][:72]:<72} [{', '.join(c['evidence'])[:34]}]")

    _h("11. Issue triage: a condition node picks the branch, the other branch is SKIPPED")
    vid_t, _ = service.publish_workflow(store, ws, uid, service.template_text("issue_triage"))
    issue_ids = service.import_notes(store, ws, service.fixture_set("issues"))
    for label, picked in (("all four issues", issue_ids), ("only the docs typo", issue_ids[3:])):
        r_t = engine.start_run(ws, vid_t, {"goal": "Triage this week's incoming issues", "notes": picked},
                               uid, "scripted")
        engine.run(r_t)
        state = approve(engine, r_t)
        cond = next((json.loads(e["payload_json"]) for e in store.events(r_t) if e["kind"] == "condition.evaluated"), {})
        steps = {x["node_id"]: x["status"] for x in store.all("SELECT node_id, status FROM step WHERE run_id=? "
                                                                "AND iter=''", r_t)}
        skipped = [n for n, st in steps.items() if st == "SKIPPED"]
        print(f"  {label:<20} severity -> {cond.get('passed')} ({cond.get('reason', '')[:44]}); {state}; "
              f"skipped: {', '.join(skipped)}")
    quiet_run = r_t
    mcp_calls = store.one("SELECT COUNT(*) AS n FROM tool_call WHERE tool_id LIKE 'mcp.%' AND decision='allowed'")["n"]
    print(f"  glossary lookups went through the bundled MCP server over stdio: {mcp_calls} allowed calls")

    _h("12. Pause, resume and fork")
    rid_p = engine.start_run(ws, vid, {"goal": "Summarise the Harbor Lights pilot", "notes": ids}, uid, "scripted")
    engine.pause(rid_p, uid)
    print(f"  paused before the first step: run() returns {engine.run(rid_p)}")
    print(f"  resume -> {engine.resume(rid_p, uid)}; approve -> {approve(engine, rid_p)}")
    fork_id = engine.fork(quiet_run, "severity", uid)
    engine.run(fork_id)
    copied = store.one("SELECT COUNT(*) AS n FROM step WHERE run_id=? AND copied_from IS NOT NULL", fork_id)["n"]
    rep_f = service.replay(store, fork_id)
    print(f"  fork of the quiet triage at 'severity': {copied} earlier steps reused, state "
          f"{store.one('SELECT state FROM run WHERE id=?', fork_id)['state']}, offline replay match={rep_f['match']}")

    _h("13. Checkpoints: rebuild every run from its journal alone and compare")
    from agentfoundry.checkpoint import verify_projection
    for r in store.all("SELECT id FROM run WHERE mode='live' ORDER BY created_at LIMIT 6"):
        v = verify_projection(store, r["id"])
        print(f"  {r['id']}  {v['state']:<17} {v['events']:>3} events  projection "
              f"{'matches' if v['ok'] else 'DIFFERS: ' + '; '.join(v['problems'])}")

    _h("14. Memory: opt-in, cited, searchable, deletable")
    mids = service.remember_run(store, ws, uid, rid_d)
    print(f"  saved {len(mids)} items from run {rid_d}")
    for m in store.memory_search(ws, "negative amount duplicate order", 2):
        print(f"  hit {m['id']} [{m['source_ref']}] {m['title'][:60]}")
    store.memory_delete(ws, mids[0], uid)
    print(f"  deleted {mids[0]}: {len(store.tombstones(ws))} tombstone(s), text gone, the fact it existed kept")

    _h("15. Evidence bundle, backup and restore")
    from agentfoundry.portability import backup, export_run, restore, verify_bundle
    bundle = export_run(store, ws, main_rid)
    vb = verify_bundle(bundle)
    print(f"  evidence bundle for {main_rid}: {len(bundle):,} bytes, {vb['files']} files, digests "
          f"{'OK' if vb['ok'] else 'BROKEN'}")
    bdir = home.parent / f"{home.name}-backup"
    if bdir.exists():
        shutil.rmtree(bdir)
    b = backup(store, bdir)
    rdir = home.parent / f"{home.name}-restored"
    if rdir.exists():
        shutil.rmtree(rdir)
    r = restore(bdir, rdir)
    print(f"  backup: {b['files']} files; restored copy has {r['runs']} runs, journals "
          f"{'OK' if r['chains_ok'] else 'BROKEN'}")

    if not getattr(args, "quick", False):
        _h("16. Evaluation v1: single agent vs planner-worker-reviewer (8 cases)")
        res = service.evaluate(store, ws, uid, "scripted")
        _print_eval(res)
        _h("17. Evaluation v2: 3 variants on the 30-case dev split of a 60-case corpus")
        from agentfoundry.evaluation import evaluate
        res2 = evaluate(store, ws, uid, "scripted", "dev")
        for v, x in res2["variants"].items():
            lo, hi = x["wilson95"]
            print(f"  {v:<26} {x['success']:>2}/{x['n']}  Wilson {lo:.2f}-{hi:.2f}  tokens {x['tokens']:>6}  "
                  f"failures {x['failures'] or 'none'}")
        for name, c in res2["comparisons"].items():
            print(f"  {name}: {c['mean']:+.2f} [{c['bootstrap95'][0]:+.2f}, {c['bootstrap95'][1]:+.2f}]")
        print("  The holdout half stays frozen: 'agentfoundry eval --split holdout' checks its lock first.")
        print("  With the scripted stand-in these numbers show the harness and workflow shapes, not model quality.")

    rid = main_rid
    report_path = home / service.run_summary(store, rid)["published"]["path"]
    print(f"\nPublished report: {report_path}")
    print(f"Inspect: agentfoundry --home {home} events {rid}")
    store.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="agentfoundry", description=f"AgentFoundry {__version__}: durable, auditable "
                                "multi-agent workflows")
    p.add_argument("--version", action="version", version=f"agentfoundry {__version__}")
    p.add_argument("--home", default=str(service.home_dir()), help="data folder (default .agentfoundry or $AF_HOME)")
    p.add_argument("--workspace", default="demo")
    sub = p.add_subparsers(dest="cmd", required=True, metavar="command")
    models = ["scripted", "ollama", "openai"]
    sub.add_parser("init", help="create the data folder, workspace and local user")
    sub.add_parser("migrate", help="apply database migrations and show the schema version")
    for name in ("validate", "publish"):
        sp = sub.add_parser(name, help=f"{name} a workflow")
        sp.add_argument("workflow", help=f"a JSON file or a template: {', '.join(service.TEMPLATES)}")
    sp = sub.add_parser("import", help="import notes, datasets or issues as input artifacts")
    sp.add_argument("folder", nargs="?")
    sp.add_argument("--sample", choices=sorted(service.SAMPLE_SETS))
    sp = sub.add_parser("run", help="publish a workflow, import inputs and run it to its next stop")
    sp.add_argument("workflow", nargs="?", default="document_synthesis")
    sp.add_argument("--goal", default="Summarise the Harbor Lights pilot")
    sp.add_argument("--notes", help="folder of .md/.json inputs (default: a bundled sample set)")
    sp.add_argument("--sample", default="notes", choices=sorted(service.SAMPLE_SETS))
    sp.add_argument("--model", default="scripted", choices=models)
    for name, text in (("status", "show a run"), ("resume", "continue a paused or interrupted run"),
                       ("cancel", "cancel a run"), ("pause", "pause a run at the next step boundary"),
                       ("replay", "replay a run offline from its recordings"), ("verify", "check a run's hash chain"),
                       ("trace", "per-step timing"), ("checkpoint", "rebuild state from the journal and compare")):
        sub.add_parser(name, help=text).add_argument("run")
    sp = sub.add_parser("fork", help="re-run from a step, reusing the work before it")
    sp.add_argument("run")
    sp.add_argument("--at", required=True, help="node id to re-run from")
    sp.add_argument("--model", choices=models)
    sp = sub.add_parser("events", help="print a run's journal")
    sp.add_argument("run")
    sp.add_argument("--after", type=int, default=0)
    sub.add_parser("approvals", help="list pending approvals").add_argument("--preview", action="store_true")
    for name in ("approve", "deny"):
        sp = sub.add_parser(name, help=f"{name} a pending action")
        sp.add_argument("approval")
        sp.add_argument("--digest", help="first characters of the intent digest you reviewed")
        sp.add_argument("--reason")
    sp = sub.add_parser("memory", help="workspace memory: list, search, add, delete, remember RUN")
    sp.add_argument("action", choices=["list", "search", "add", "delete", "remember"])
    sp.add_argument("text", nargs="*")
    sp = sub.add_parser("export", help="write a run's evidence bundle (zip)")
    sp.add_argument("run")
    sp.add_argument("--out")
    sub.add_parser("verify-bundle", help="check an evidence bundle's digests").add_argument("bundle")
    sub.add_parser("backup", help="consistent backup of the data folder").add_argument("dest")
    sub.add_parser("restore", help="restore a backup into an empty --home").add_argument("src")
    sp = sub.add_parser("retention", help="remove old unused inputs (dry run unless --apply)")
    sp.add_argument("--days", type=float, default=30)
    sp.add_argument("--apply", action="store_true")
    sp = sub.add_parser("evaluate", help="v1 evaluation: 8 cases, single agent vs team")
    sp.add_argument("--model", default="scripted", choices=models)
    sp.add_argument("--json")
    sp = sub.add_parser("eval", help="v2 evaluation: 60-case corpus, three variants, frozen holdout")
    sp.add_argument("--split", default="dev", choices=["dev", "holdout", "all"])
    sp.add_argument("--model", default="scripted", choices=models)
    sp.add_argument("--limit", type=int)
    sp.add_argument("--variants", nargs="*")
    sp.add_argument("--json")
    sp = sub.add_parser("mcp", help="talk to the bundled MCP server")
    sp.add_argument("action", choices=["probe", "lookup"])
    sp.add_argument("term", nargs="?")
    sub.add_parser("seed", help="fill the data folder with a synthetic demo workspace").add_argument(
        "--force", action="store_true", help="seed even if runs already exist")
    sub.add_parser("doctor", help="check schema, MCP, holdout lock, journals and projections")
    sub.add_parser("metrics", help="Prometheus metrics")
    sp = sub.add_parser("passwd", help="set a sign-in password for the web UI")
    sp.add_argument("--user", default="local")
    sp = sub.add_parser("user", help="workspace members: list, add, grant, revoke")
    sp.add_argument("action", choices=["list", "add", "grant", "revoke"])
    sp.add_argument("name", nargs="?")
    sp.add_argument("--roles", help="comma separated: admin,operator,reviewer,viewer")
    sp.add_argument("--model", action="store_true", help="a model account (can never approve)")
    sp = sub.add_parser("serve", help="run the web workbench and API")
    sp.add_argument("--port", type=int, default=8765)
    sp.add_argument("--host", default=os.environ.get("AF_HOST", "127.0.0.1"))
    sp = sub.add_parser("demo", help="scripted tour of every feature, offline")
    sp.add_argument("--quick", action="store_true", help="skip the evaluation sections")
    sp.set_defaults(demo=True)
    args = p.parse_args(argv)
    if args.cmd == "demo" and args.home == str(service.home_dir()):
        args.home = os.environ.get("AF_DEMO_HOME") or "demo-output"
    if args.cmd == "user" and args.action != "list" and not args.name:
        p.error("user add/grant/revoke needs a name")
    handlers = {"init": cmd_init, "validate": cmd_validate, "publish": cmd_publish, "import": cmd_import,
                "run": cmd_run, "status": cmd_status, "events": cmd_events, "approvals": cmd_approvals,
                "approve": lambda a: cmd_decide(a, "approve"), "deny": lambda a: cmd_decide(a, "deny"),
                "resume": cmd_resume, "cancel": cmd_cancel, "replay": cmd_replay, "verify": cmd_verify,
                "evaluate": cmd_evaluate, "serve": cmd_serve, "demo": cmd_demo, "pause": cmd_pause,
                "fork": cmd_fork, "trace": cmd_trace, "checkpoint": cmd_checkpoint, "memory": cmd_memory,
                "export": cmd_export, "verify-bundle": cmd_verify_bundle, "backup": cmd_backup,
                "restore": cmd_restore, "retention": cmd_retention, "eval": cmd_eval, "mcp": cmd_mcp,
                "doctor": cmd_doctor, "metrics": cmd_metrics, "passwd": cmd_passwd, "user": cmd_user,
                "migrate": cmd_migrate, "seed": cmd_seed}
    try:
        return handlers[args.cmd](args)
    except (KeyError, ValueError, PermissionError, FileExistsError, FileNotFoundError) as exc:
        print(f"error: {exc}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
