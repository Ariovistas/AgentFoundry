"""Synthetic demo workspace for the web UI, screenshots and `docker compose up`.

Leaves three succeeded runs (notes, triage escalation, triage quiet), a forked run, a data review
waiting for approval, memory items, a dev evaluation and two extra members. Everything is offline
and uses the scripted model; every name and value is made up.
"""

from __future__ import annotations

from agentfoundry import broker, service
from agentfoundry.engine import Engine
from agentfoundry.evaluation import evaluate
from agentfoundry.models import make_model
from agentfoundry.store import Store


def seed(home: str) -> dict[str, str]:
    """Fill a data folder with a fully synthetic workspace. Returns the ids of the interesting runs."""
    s = Store(home)
    ws, uid, _ = s.bootstrap("demo")
    e = Engine(s, make_model("scripted"))

    def approve(rid: str) -> None:
        for a in service.pending_approvals(s, ws):
            if a["run_id"] == rid:
                broker.decide(s, a["approval_id"], uid, a["intent_digest"], "approve", e.clock(), "checked the preview")
                e.after_decision(rid)

    versions = {t: service.publish_workflow(s, ws, uid, service.template_text(t))[0]
                for t in ("single_agent", "issue_triage", "structured_data_review", "document_synthesis")}
    notes = service.import_notes(s, ws, service.fixture_set("notes"))
    issues = service.import_notes(s, ws, service.fixture_set("issues"))
    data = service.import_notes(s, ws, service.fixture_set("datasets"))

    r1 = e.start_run(ws, versions["document_synthesis"], {"goal": "Summarise the Harbor Lights pilot", "notes": notes},
                     uid, "scripted")
    e.run(r1)
    approve(r1)
    r2 = e.start_run(ws, versions["issue_triage"], {"goal": "Triage this week's incoming issues", "notes": issues},
                     uid, "scripted")
    e.run(r2)
    approve(r2)
    r3 = e.start_run(ws, versions["issue_triage"], {"goal": "Triage the docs typo", "notes": issues[3:]}, uid, "scripted")
    e.run(r3)
    f = e.fork(r3, "severity", uid)
    e.run(f)
    service.remember_run(s, ws, uid, r1)
    service.remember_run(s, ws, uid, r2)
    evaluate(s, ws, uid, "scripted", "dev")
    r4 = e.start_run(ws, versions["structured_data_review"],
                     {"goal": "Review the Q3 order export for data quality risks", "notes": data}, uid, "scripted")
    e.run(r4)
    s.add_user(ws, "priya", ["reviewer"])
    s.add_user(ws, "ci-bot", ["viewer"], kind="model")
    s.close()
    return {"document": r1, "escalation": r2, "quiet": r3, "fork": f, "waiting": r4}
