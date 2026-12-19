import json

import pytest

from agentfoundry import service
from agentfoundry.engine import Engine
from agentfoundry.models import ScriptedModel
from agentfoundry.store import Store

GOAL = "Summarise the Harbor Lights pilot"


class Clock:
    def __init__(self, t: float = 1_800_000_000.0):
        self.t = t

    def __call__(self) -> float:
        self.t += 0.001
        return self.t


@pytest.fixture
def env(tmp_path):
    store = Store(tmp_path / "home")
    ws, uid, _ = store.bootstrap("demo")
    vid, _ = service.publish_workflow(store, ws, uid, service.template_text("document_synthesis"))
    ids = service.import_notes(store, ws, service.fixture_notes())
    clock = Clock()

    class Env:
        pass

    e = Env()
    e.store, e.ws, e.uid, e.vid, e.ids, e.clock, e.home = store, ws, uid, vid, ids, clock, tmp_path / "home"

    def engine(model=None, **kw):
        return Engine(store, model or ScriptedModel(), clock=clock, **kw)

    def start(model=None, vid=None, **kw):
        eng = engine(model, **kw)
        rid = eng.start_run(ws, vid or e.vid, {"goal": GOAL, "notes": ids}, uid, "scripted")
        return eng, rid

    e.engine, e.start = engine, start
    yield e
    store.close()


def state(store, rid):
    return store.one("SELECT state FROM run WHERE id=?", rid)["state"]


def kinds(store, rid):
    return [r["kind"] for r in store.events(rid)]


def doc(name="document_synthesis"):
    return json.loads(service.template_text(name))
