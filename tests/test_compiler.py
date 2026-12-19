import copy
import json

import pytest

from agentfoundry.canonical import CanonicalError, digest, strict_loads
from agentfoundry.compiler import compile_workflow

from conftest import doc


def nodes(d):
    return {n["id"]: n for n in d["nodes"]}


def codes(d):
    return {x.code for x in compile_workflow(d).diagnostics}


@pytest.mark.parametrize("name", ["document_synthesis", "single_agent", "eval_team", "eval_single"])
def test_templates_compile(name):
    res = compile_workflow(doc(name))
    assert res.ok, res.diagnostics
    assert res.ir["order"][0] == "start" and res.ir["order"][-1] == "end"


def test_digest_ignores_key_order_and_whitespace():
    d = doc()
    shuffled = json.dumps(d, indent=4, sort_keys=False)
    reordered = json.loads(json.dumps(d, sort_keys=True))
    a, b = compile_workflow(shuffled), compile_workflow(reordered)
    assert a.source_digest == b.source_digest and a.ir["digest"] == b.ir["digest"]


def test_changing_a_node_changes_the_digest():
    d = doc()
    nodes(d)["review"]["config"]["max_revisions"] = 1
    assert compile_workflow(d).source_digest != compile_workflow(doc()).source_digest


def test_strict_json_rejects_duplicates_and_nan():
    with pytest.raises(CanonicalError):
        strict_loads('{"a": 1, "a": 2}')
    with pytest.raises(CanonicalError):
        strict_loads('{"a": NaN}')
    res = compile_workflow('{"schema_version": 1, "schema_version": 1}')
    assert not res.ok and res.diagnostics[0].code == "SCHEMA"
    assert digest({"b": 1, "a": 2}) == digest({"a": 2, "b": 1})


MUTATIONS = {
    "UNKNOWN_FIELD": lambda d: d.update(extra=True),
    "UNKNOWN_KIND": lambda d: nodes(d)["gather"].update(kind="python"),
    "DUPLICATE_ID": lambda d: d["nodes"].append(copy.deepcopy(nodes(d)["end"])),
    "START_COUNT": lambda d: nodes(d)["start"].update(kind="end", inputs={"result": {"literal": "x"}}),
    "UNBOUND_INPUT": lambda d: nodes(d)["review"]["inputs"].pop("goal"),
    "PORT_TYPE": lambda d: nodes(d)["review"]["inputs"].update(findings={"ref": "work.results"}),
    "GRAPH_CYCLE": lambda d: nodes(d)["plan"]["inputs"].update(goal={"ref": "review.report"}),
    "UNREACHABLE": lambda d: d["nodes"].append({"id": "orphan", "kind": "end", "inputs": {"result": {"literal": "x"}}}),
    "NO_END": lambda d: d.update(nodes=[n for n in d["nodes"] if n["kind"] != "end"]),
    "EFFECT_POLICY": lambda d: nodes(d)["publish"]["inputs"].update(report={"ref": "review.report"}),
    "RESOURCE_BOUND": lambda d: d["limits"].update(max_tokens=4000),
}


@pytest.mark.parametrize("code", sorted(MUTATIONS))
def test_invalid_graph_corpus(code):
    d = doc()
    MUTATIONS[code](d)
    assert code in codes(d)


def test_unbounded_expansion_rules():
    d = doc()
    nodes(d)["work"]["config"].pop("max")
    assert "UNBOUNDED_EXPANSION" in codes(d)
    d = doc()
    nodes(d)["work"]["config"]["max"] = 9
    assert "UNBOUNDED_EXPANSION" in codes(d)
    d = doc()
    nodes(d)["plan"]["config"]["max_tasks"] = 50
    assert "UNBOUNDED_EXPANSION" in codes(d)


def test_write_tools_cannot_be_handed_to_workers_or_registered_by_name():
    d = doc()
    nodes(d)["plan"]["config"]["worker_tools"] = ["read_note", "shell"]
    assert "EFFECT_POLICY" in codes(d)
    d = doc()
    nodes(d)["publish"]["config"]["tool"] = "send_email"
    assert "EFFECT_POLICY" in codes(d)


def test_literal_type_is_checked():
    d = doc()
    nodes(d)["publish"]["inputs"]["name"] = {"literal": 42}
    assert "PORT_TYPE" in codes(d)


def test_diagnostics_carry_a_path():
    d = doc()
    nodes(d)["review"]["inputs"].update(findings={"ref": "work.results"})
    diag = next(x for x in compile_workflow(d).diagnostics if x.code == "PORT_TYPE")
    assert diag.path == "$.nodes[4].inputs.findings" and "join" in diag.message
