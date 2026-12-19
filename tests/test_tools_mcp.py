"""Deterministic tools and the bundled MCP stdio server, including deliberate faults."""
import json

import pytest

from agentfoundry import service, tools
from agentfoundry.mcp import client
from agentfoundry.mcp.client import McpError


def dataset(name):
    for title, text in service.fixture_set("datasets"):
        if title.startswith(name):
            return text
    raise AssertionError(name)


def test_check_rows_finds_missing_duplicate_and_bad_values():
    out = tools.check_rows("a_x", dataset("customers"))
    rules = {v["rule"] for v in out["violations"]}
    assert {"missing_value", "duplicate_key"} <= rules
    assert out["rows"] == 7
    for v in out["violations"]:
        assert all(r.startswith("a_x#") for r in v["rows"])


def test_check_rows_on_clean_data_has_no_violations():
    text = json.dumps([{"id": "1", "amount": 2}, {"id": "2", "amount": 3}])
    assert tools.check_rows("a", text)["violations"] == []


def test_check_rows_rejects_non_records():
    out = tools.check_rows("a", "just some prose")
    assert out["rows"] == 0


@pytest.mark.parametrize("op,expect", [("sum", "102.00"), ("count", 3), ("min", "26.75"), ("max", "41.25")])
def test_calc_uses_exact_decimals(op, expect):
    text = json.dumps({"rows": [{"amount": 26.75}, {"amount": 34.0}, {"amount": 41.25}]})
    out = tools.calc("a", text, "amount", op)
    assert out["n"] == 3
    assert str(out["value"]) == str(expect)


def test_calc_on_missing_field_reports_none():
    out = tools.calc("a", dataset("customers"), "amount", "sum")
    assert out["n"] == 0 and out["value"] is None


def test_word_stats_counts():
    assert tools.word_stats("hello world. hi") == {"words": 3, "sentences": 2, "long_words": 0}


def test_split_passages_and_search_rank_relevant_text():
    text = "# Pilot\n\nThe Harbor Lights pilot cut costs.\n\nUnrelated weather notes."
    ps = tools.split_passages("a_1", text)
    assert ps and all(p["id"].startswith("a_1#") for p in ps)
    hits = tools.search(ps, "harbor pilot costs", 2)
    assert "Harbor" in hits[0]["text"]


def test_note_title_prefers_heading():
    assert tools.note_title("# Launch notes\nbody", "fallback") == "Launch notes"
    assert tools.note_title("", "fallback") == "fallback"


def test_registry_entries_have_stable_digests():
    for tool in tools.REGISTRY.values():
        d = tool.as_dict()
        assert len(d["schema_digest"]) == 64
        assert d["effect"] in ("PURE_READ", "OWNED_WRITE")


def test_mcp_probe_and_lookup():
    p = client.probe()
    assert p["ok"] and set(p["tools"]) == {"glossary_lookup", "word_stats"}
    got = client.call_tool("mcp.glossary_lookup", {"term": "SLA"})
    assert got["found"] is True and "Service level" in got["definition"]


def test_mcp_lookup_unknown_term():
    got = client.call_tool("mcp.glossary_lookup", {"term": "zzzz-not-a-term"})
    assert got["found"] is False


def test_mcp_word_stats_matches_local_tool():
    got = client.call_tool("mcp.word_stats", {"text": "hello world. hi"})
    assert got == tools.word_stats("hello world. hi")


def test_mcp_unpinned_tool_is_refused():
    with pytest.raises(McpError) as e:
        client.call_tool("mcp.shell", {})
    assert e.value.code == "TOOL_UNKNOWN"


@pytest.mark.parametrize("fault,code", [
    ("drift", "SCHEMA_DRIFT"),
    ("garbage", "TOOL_FAILED"),
    ("notify", "UNEXPECTED_MESSAGE"),
    ("wrong_id", "TOOL_FAILED"),
    ("old_version", "VERSION_UNSUPPORTED"),
])
def test_mcp_faults_fail_closed(monkeypatch, fault, code):
    monkeypatch.setenv("AF_MCP_FAULT", fault)
    with pytest.raises(McpError) as e:
        client.call_tool("mcp.glossary_lookup", {"term": "SLA"})
    assert e.value.code == code


def test_mcp_probe_reports_fault_without_raising(monkeypatch):
    monkeypatch.setenv("AF_MCP_FAULT", "drift")
    p = client.probe()
    assert p["ok"] is False and p["code"] == "SCHEMA_DRIFT"


def test_pinned_catalog_is_two_sha256_digests():
    cat = client.pinned_catalog()
    assert set(cat) == {"glossary_lookup", "word_stats"}
    assert all(len(v) == 64 for v in cat.values())
