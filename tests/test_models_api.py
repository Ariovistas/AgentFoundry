import json
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from agentfoundry import service
from agentfoundry.api import create_app
from agentfoundry.models import ModelRequest, ModelUnsupported, OllamaModel, OpenAICompatModel
from agentfoundry.schemas import FINDING
from agentfoundry.store import Store


def test_ollama_must_be_loopback(monkeypatch):
    monkeypatch.delenv("AF_ALLOW_REMOTE_MODEL", raising=False)
    with pytest.raises(ModelUnsupported):
        OllamaModel(base_url="http://models.example.test:11434")
    OllamaModel(base_url="http://127.0.0.1:11434")


def test_openai_adapter_needs_your_own_settings(monkeypatch):
    for k in ("AF_OPENAI_URL", "AF_OPENAI_MODEL", "AF_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    with pytest.raises(ModelUnsupported):
        OpenAICompatModel()


def test_ollama_request_shape_and_parse(monkeypatch):
    seen = {}

    class R:
        def __init__(self, status, body):
            self.status_code, self._body = status, body
            self.content = json.dumps(body).encode()
            self.text = self.content.decode()

        def json(self):
            return self._body

    def fake_get(url, timeout):
        return R(200, {"models": [{"name": "llama3.2:3b", "digest": "sha256:abc"}]})

    def fake_post(url, json, timeout):
        seen.update(url=url, body=json)
        return R(200, {"message": {"content": '{"task_id": "t1", "points": []}'}, "prompt_eval_count": 50,
                       "eval_count": 9})

    monkeypatch.setattr(httpx, "get", fake_get)
    monkeypatch.setattr(httpx, "post", fake_post)
    m = OllamaModel(base_url="http://127.0.0.1:11434")
    assert m.describe()["digest"] == "sha256:abc"
    resp = m.generate(ModelRequest("worker", "sys", {"x": 1}, FINDING, 256), 5)
    assert seen["url"].endswith("/api/chat") and seen["body"]["format"] == FINDING
    assert seen["body"]["options"]["num_predict"] == 256 and seen["body"]["stream"] is False
    assert "untrusted material" in seen["body"]["messages"][1]["content"]
    assert resp.output_tokens == 9 and resp.model_digest == "sha256:abc"


def test_ollama_missing_model_is_not_downloaded(monkeypatch):
    class R:
        def json(self):
            return {"models": []}
    monkeypatch.setattr(httpx, "get", lambda url, timeout: R())
    with pytest.raises(ModelUnsupported):
        OllamaModel(base_url="http://127.0.0.1:11434").describe()


@pytest.fixture
def client(tmp_path):
    home = tmp_path / "h"
    app = create_app(str(home))
    s = Store(home)
    ws = s.workspace_id("demo")
    uid = s.one("SELECT id FROM user WHERE name='local'")["id"]
    token = s.rotate_token(uid)
    _, viewer_token = s.add_user(ws, "viewer", ["viewer"])
    s.close()
    c = TestClient(app)
    c.headers.update({"Authorization": f"Bearer {token}"})
    return c, viewer_token


def wait_for(c, rid, states, timeout=20):
    end = time.time() + timeout
    while time.time() < end:
        st = c.get(f"/api/v1/runs/{rid}").json()["state"]
        if st in states:
            return st
        time.sleep(0.05)
    raise AssertionError(f"run stuck in {st}")


def test_api_end_to_end(client):
    c, viewer_token = client
    assert TestClient(c.app).get("/api/v1/workflows").status_code == 401
    bad = json.loads(service.template_text("document_synthesis"))
    bad["nodes"][4]["inputs"]["findings"] = {"ref": "work.results"}
    r = c.post("/api/v1/versions", content=json.dumps(bad))
    assert r.status_code == 422 and r.json()["details"][0]["code"] == "PORT_TYPE"
    r = c.post("/api/v1/versions", content=service.template_text("document_synthesis"))
    assert r.status_code == 201
    vid = r.json()["version"]
    ids = c.post("/api/v1/notes/sample").json()["ids"]
    body = {"goal": "Summarise the Harbor Lights pilot", "notes": ids}
    r1 = c.post(f"/api/v1/versions/{vid}/runs", json=body, headers={"Idempotency-Key": "k1"})
    assert r1.status_code == 202
    r2 = c.post(f"/api/v1/versions/{vid}/runs", json=body, headers={"Idempotency-Key": "k1"})
    assert r2.json() == r1.json()
    r3 = c.post(f"/api/v1/versions/{vid}/runs", json={**body, "goal": "Something else entirely"},
                headers={"Idempotency-Key": "k1"})
    assert r3.status_code == 409
    rid = r1.json()["run"]
    assert wait_for(c, rid, {"WAITING_APPROVAL"}) == "WAITING_APPROVAL"
    ap = c.get("/api/v1/approvals").json()[0]
    assert ap["preview"].startswith("# Summary:")
    vr = c.post(f"/api/v1/approvals/{ap['approval_id']}/decision",
                json={"intent_digest": ap["intent_digest"], "decision": "approve"},
                headers={"Authorization": f"Bearer {viewer_token}"})
    assert vr.status_code == 403
    stale = c.post(f"/api/v1/approvals/{ap['approval_id']}/decision", json={"intent_digest": "0" * 64, "decision": "approve"})
    assert stale.status_code == 409 and stale.json()["code"] == "STALE_INTENT"
    ok = c.post(f"/api/v1/approvals/{ap['approval_id']}/decision",
                json={"intent_digest": ap["intent_digest"], "decision": "approve"})
    assert ok.status_code == 200
    assert wait_for(c, rid, {"SUCCEEDED", "FAILED"}) == "SUCCEEDED"
    assert c.get(f"/api/v1/runs/{rid}/report").text.startswith("# Summary:")
    assert c.get(f"/api/v1/runs/{rid}/verify").json()["ok"]
    assert c.post(f"/api/v1/runs/{rid}/replay").json()["match"]
    events = c.get(f"/api/v1/runs/{rid}/events?after=40").json()
    assert events[0]["seq"] == 41
    assert c.get("/api/v1/runs/run_doesnotexist").status_code == 404
    assert "<title>AgentFoundry</title>" in c.get("/").text


def test_viewer_cannot_start_runs(client):
    c, viewer_token = client
    vid = c.post("/api/v1/versions", content=service.template_text("single_agent")).json()["version"]
    r = c.post(f"/api/v1/versions/{vid}/runs", json={"goal": "goal", "notes": []},
               headers={"Authorization": f"Bearer {viewer_token}"})
    assert r.status_code == 403
