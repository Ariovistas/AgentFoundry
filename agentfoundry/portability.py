"""Evidence export, backup and restore, and retention (plan capabilities C15 and C16).

- export_run: a zip with the run summary, the full event journal, model and tool recordings,
  approvals, receipts and every artifact the run used, plus a manifest of SHA-256 digests.
  verify_bundle re-checks every digest and the event hash chain offline, with no database.
- backup / restore: a consistent SQLite snapshot (the online backup API) plus blobs. Restore
  goes into a new, empty home and refuses to overwrite one that holds data.
- apply_retention: drop artifacts older than a cut-off that no run still references, leaving a
  tombstone. Journals are never edited.
"""

from __future__ import annotations

import hashlib
import io
import json
import shutil
import sqlite3
import time
import zipfile
from pathlib import Path
from typing import Any

from agentfoundry import __version__
from agentfoundry.canonical import canonical_bytes, digest, sha256_bytes
from agentfoundry.store import Store

BUNDLE_FORMAT = "agentfoundry-evidence-1"
BACKUP_FORMAT = "agentfoundry-backup-1"


def _rows(store: Store, sql: str, *args: Any) -> list[dict[str, Any]]:
    return [dict(r) for r in store.all(sql, *args)]


def export_run(store: Store, ws: str, run_id: str) -> bytes:
    run = store.one("SELECT * FROM run WHERE id=? AND workspace_id=?", run_id, ws)
    if run is None:
        raise KeyError("no such run in this workspace")
    from agentfoundry.service import run_summary
    inputs = json.loads(run["inputs_json"])
    files: dict[str, bytes] = {
        "run.json": json.dumps(run_summary(store, run_id), indent=1, sort_keys=True).encode(),
        "events.jsonl": "".join(json.dumps(dict(e), sort_keys=True) + "\n"
                                for e in store.events(run_id)).encode(),
        "model_calls.json": json.dumps(_rows(store, "SELECT * FROM model_call WHERE run_id=? ORDER BY id", run_id),
                                       indent=1, sort_keys=True).encode(),
        "tool_calls.json": json.dumps(_rows(store, "SELECT * FROM tool_call WHERE run_id=? ORDER BY id", run_id),
                                      indent=1, sort_keys=True).encode(),
        "actions.json": json.dumps(_rows(store, """SELECT ac.*, ap.decision, ap.actor_id AS decided_by, ap.reason, ap.decided_at
                                                   FROM action ac LEFT JOIN approval ap ON ap.action_id=ac.id
                                                   WHERE ac.run_id=?""", run_id), indent=1, sort_keys=True).encode(),
        "workflow_ir.json": store.one("SELECT ir_json FROM workflow_version WHERE id=?", run["version_id"])["ir_json"].encode(),
    }
    for aid in inputs["notes"]:
        art = store.artifact(ws, aid)
        if art is not None and art["revoked_at"] is None:
            files[f"artifacts/{aid}"] = store.read_artifact(ws, aid)
    manifest = {"format": BUNDLE_FORMAT, "agentfoundry": __version__, "run": run_id, "state": run["state"],
                "head_hash": run["head_hash"], "created_at": round(time.time(), 3),
                "files": {name: sha256_bytes(data) for name, data in sorted(files.items())}}
    manifest["digest"] = digest({k: v for k, v in manifest.items() if k != "created_at"})
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in sorted(files.items()):
            zi = zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
            zf.writestr(zi, data)
        zf.writestr(zipfile.ZipInfo("manifest.json", date_time=(2026, 1, 1, 0, 0, 0)),
                    json.dumps(manifest, indent=1, sort_keys=True))
    return buf.getvalue()


def verify_bundle(data: bytes) -> dict[str, Any]:
    """Offline check: every file digest, the manifest digest and the event hash chain."""
    problems: list[str] = []
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        names = set(zf.namelist())
        if "manifest.json" not in names:
            return {"ok": False, "problems": ["manifest.json is missing"]}
        manifest = json.loads(zf.read("manifest.json"))
        if manifest.get("format") != BUNDLE_FORMAT:
            problems.append(f"unknown bundle format {manifest.get('format')!r}")
        if manifest.get("digest") != digest({k: v for k, v in manifest.items() if k not in ("created_at", "digest")}):
            problems.append("manifest digest does not match its contents")
        for name, want in manifest.get("files", {}).items():
            if name not in names:
                problems.append(f"{name} is listed but missing")
            elif sha256_bytes(zf.read(name)) != want:
                problems.append(f"{name} was changed after export")
        extra = names - set(manifest.get("files", {})) - {"manifest.json"}
        problems += [f"{n} is not in the manifest" for n in sorted(extra)]
        prev, count = "", 0
        if "events.jsonl" in names:
            for line in zf.read("events.jsonl").decode().splitlines():
                e = json.loads(line)
                count += 1
                if e["prev_hash"] != prev:
                    problems.append(f"event chain breaks at seq {e['seq']}")
                    break
                h = sha256_bytes(canonical_bytes({"run": manifest.get("run"), "seq": e["seq"], "kind": e["kind"],
                                                  "ts": e["ts"], "actor": e["actor"], "node": e["node"],
                                                  "payload": e["payload_digest"], "prev": prev}))
                if h != e["hash"] or digest(json.loads(e["payload_json"])) != e["payload_digest"]:
                    problems.append(f"event hash mismatch at seq {e['seq']}")
                    break
                prev = h
            if not problems and prev != manifest.get("head_hash"):
                problems.append("last event does not match the recorded head hash")
    return {"ok": not problems, "run": manifest.get("run"), "files": len(manifest.get("files", {})),
            "events": count, "problems": problems[:10]}


def backup(store: Store, dest: str | Path) -> dict[str, Any]:
    """Write a consistent snapshot to a new folder: database, blobs, outputs and a manifest."""
    dest = Path(dest)
    if dest.exists() and any(dest.iterdir()):
        raise FileExistsError(f"{dest} is not empty; backups never overwrite")
    dest.mkdir(parents=True, exist_ok=True)
    target = sqlite3.connect(dest / "agentfoundry.db")
    with target:
        store.conn.backup(target)
    target.close()
    for folder in ("blobs", "outputs"):
        if (store.home / folder).exists():
            shutil.copytree(store.home / folder, dest / folder)
    shutil.copy2(store.home / "server.key", dest / "server.key")
    files = {}
    for p in sorted(dest.rglob("*")):
        if p.is_file() and p.name != "backup.json":
            files[str(p.relative_to(dest))] = hashlib.sha256(p.read_bytes()).hexdigest()
    schema = sqlite3.connect(dest / "agentfoundry.db").execute(
        "SELECT value FROM meta WHERE key='schema_version'").fetchone()[0]
    manifest = {"format": BACKUP_FORMAT, "agentfoundry": __version__, "schema_version": int(schema),
                "created_at": round(time.time(), 3), "files": files}
    (dest / "backup.json").write_text(json.dumps(manifest, indent=1, sort_keys=True))
    return {"path": str(dest), "files": len(files), "schema_version": int(schema)}


def restore(src: str | Path, home: str | Path) -> dict[str, Any]:
    """Restore a backup into an empty home after checking every file digest."""
    src, home = Path(src), Path(home)
    manifest = json.loads((src / "backup.json").read_text())
    if manifest.get("format") != BACKUP_FORMAT:
        raise ValueError("not an AgentFoundry backup")
    for name, want in manifest["files"].items():
        p = src / name
        if not p.is_file() or hashlib.sha256(p.read_bytes()).hexdigest() != want:
            raise ValueError(f"backup file {name} is missing or changed; nothing was restored")
    if home.exists() and any(home.iterdir()):
        raise FileExistsError(f"{home} is not empty; restore only into a new home")
    home.mkdir(parents=True, exist_ok=True)
    for name in manifest["files"]:
        (home / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src / name, home / name)
    store = Store(home)  # runs migrations if the backup came from an older schema
    try:
        runs = store.one("SELECT COUNT(*) AS n FROM run")["n"]
        bad = [r["id"] for r in store.all("SELECT id FROM run") if not store.verify_chain(r["id"])[0]]
    finally:
        store.close()
    return {"home": str(home), "runs": runs, "chains_ok": not bad, "broken_chains": bad[:5]}


def apply_retention(store: Store, ws: str, older_than_days: float, actor: str, now: float | None = None,
                    dry_run: bool = False) -> dict[str, Any]:
    """Remove input artifacts older than the cut-off that no active run uses. Reports are kept."""
    now = now or time.time()
    cutoff = now - older_than_days * 86400
    in_use: set[str] = set()
    for r in store.all("SELECT inputs_json FROM run WHERE workspace_id=? AND state NOT IN "
                       "('SUCCEEDED','FAILED','CANCELLED')", ws):
        in_use |= set(json.loads(r["inputs_json"])["notes"])
    candidates = [a for a in store.all("SELECT * FROM artifact WHERE workspace_id=? AND created_at<? AND "
                                       "revoked_at IS NULL AND classification='input'", ws, cutoff)
                  if a["id"] not in in_use]
    if dry_run:
        return {"would_remove": [a["id"] for a in candidates], "kept_in_use": sorted(in_use)}
    removed = []
    for a in candidates:
        shared = store.one("SELECT COUNT(*) AS n FROM artifact WHERE sha256=? AND id!=? AND revoked_at IS NULL",
                           a["sha256"], a["id"])["n"]
        with store.tx() as c:
            c.execute("UPDATE artifact SET revoked_at=? WHERE id=?", (now, a["id"]))
            c.execute("INSERT INTO tombstone(workspace_id,kind,ref,reason,ts) VALUES(?,?,?,?,?)",
                      (ws, "artifact", a["id"], f"retention: older than {older_than_days:g} days", now))
        if not shared:
            blob = store.home / a["storage_key"]
            if blob.exists():
                blob.unlink()
        removed.append(a["id"])
    store.audit(actor, ws, "retention.applied", {"removed": len(removed), "days": older_than_days})
    return {"removed": removed, "kept_in_use": sorted(in_use)}
