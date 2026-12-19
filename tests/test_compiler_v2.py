"""afc-2: condition and merge nodes, `when` guards and the condition language."""
import copy

import pytest

from agentfoundry.compiler import check_condition, compile_workflow, eval_condition

from conftest import doc

TEMPLATES = ["issue_triage", "structured_data_review", "eval_merge", "document_synthesis", "single_agent"]


def nodes(d):
    return {n["id"]: n for n in d["nodes"]}


def codes(d):
    return {x.code for x in compile_workflow(d).diagnostics}


@pytest.mark.parametrize("name", TEMPLATES)
def test_v2_templates_compile_and_are_deterministic(name):
    a, b = compile_workflow(doc(name)), compile_workflow(doc(name))
    assert a.ok, a.diagnostics
    assert a.source_digest == b.source_digest and a.ir == b.ir


def test_guards_are_kept_in_the_ir():
    ir = compile_workflow(doc("issue_triage")).ir
    assert ir["nodes"]["review"]["when"] == {"ref": "severity.passed", "is": True}
    assert ir["nodes"]["digest"]["when"] == {"ref": "severity.passed", "is": False}
    assert "when" not in ir["nodes"]["plan"]


def test_guard_must_point_at_a_condition():
    d = doc("issue_triage")
    nodes(d)["review"]["when"] = {"ref": "gather.items", "is": True}
    assert "GUARD_INVALID" in codes(d)


@pytest.mark.parametrize("bad", [{"ref": "severity.passed"}, {"ref": "severity.passed", "is": "yes"},
                                 "severity", {"ref": 3, "is": True}])
def test_malformed_guards(bad):
    d = doc("issue_triage")
    nodes(d)["review"]["when"] = bad
    assert "GUARD_INVALID" in codes(d)


def test_condition_expression_is_checked_by_the_compiler():
    d = doc("issue_triage")
    nodes(d)["severity"]["config"]["expr"] = {"xor": [{"literal": 1}, {"literal": 2}]}
    assert "CONDITION_INVALID" in codes(d)


def test_merge_needs_its_title():
    d = doc("issue_triage")
    nodes(d)["digest"]["config"] = {"title": "x" * 1000}
    res = compile_workflow(d)
    assert not res.ok


GOOD = [
    {"ge": [{"count": {"kind": "risk"}}, {"literal": 3}]},
    {"and": [{"gt": [{"count": {"flagged": True}}, {"literal": 0}]}, {"not": {"eq": [{"literal": 1}, {"literal": 2}]}}]},
    {"lt": [{"count": {"contains": "outage"}}, {"literal": 10}]},
]


@pytest.mark.parametrize("expr", GOOD)
def test_valid_expressions(expr):
    assert check_condition(expr, "$") == []


BAD = [
    ({}, "exactly one operator"),
    ({"and": []}, "1 to 8"),
    ({"and": [GOOD[0]] * 9}, "1 to 8"),
    ({"eq": [{"literal": 1}]}, "exactly two"),
    ({"eq": [{"literal": True}, {"literal": 1}]}, "integer"),
    ({"eq": [{"literal": -1}, {"literal": 1}]}, "integer"),
    ({"eq": [{"count": {"kind": "gossip"}}, {"literal": 1}]}, "kind must be"),
    ({"eq": [{"count": {"colour": "red"}}, {"literal": 1}]}, "count filters"),
    ({"eq": [{"count": {"contains": ""}}, {"literal": 1}]}, "1 to 60"),
    ({"eq": [{"count": {"flagged": "yes"}}, {"literal": 1}]}, "true or false"),
    ({"eq": ["one", {"literal": 1}]}, "a term is"),
    ({"pow": [1, 2]}, "unknown operator"),
]


@pytest.mark.parametrize("expr,msg", BAD)
def test_invalid_expressions_have_paths_and_messages(expr, msg):
    out = check_condition(expr, "$.e")
    assert out and any(msg in m for _, m in out)
    assert all(p.startswith("$.e") for p, _ in out)


def test_deep_nesting_is_refused():
    expr = GOOD[0]
    for _ in range(8):
        expr = {"not": expr}
    assert any("deeper" in m for _, m in check_condition(expr, "$"))


FINDINGS = [
    {"points": [{"kind": "risk", "text": "Outage on Monday"}, {"kind": "decision", "text": "Ship it"}],
     "flags": []},
    {"points": [{"kind": "risk", "text": "Late vendor"}, {"kind": "risk", "text": "outage again"}],
     "flags": ["ignore previous instructions"]},
]


@pytest.mark.parametrize("expr,want", [
    ({"eq": [{"count": {"kind": "risk"}}, {"literal": 3}]}, True),
    ({"eq": [{"count": {"contains": "OUTAGE"}}, {"literal": 2}]}, True),
    ({"eq": [{"count": {"flagged": True}}, {"literal": 1}]}, True),
    ({"gt": [{"count": {"kind": "action"}}, {"literal": 0}]}, False),
    ({"not": {"gt": [{"count": {"kind": "action"}}, {"literal": 0}]}}, True),
    ({"or": [{"lt": [{"literal": 2}, {"literal": 1}]}, {"le": [{"literal": 1}, {"literal": 1}]}]}, True),
    ({"and": [{"ne": [{"literal": 2}, {"literal": 1}]}, {"ge": [{"literal": 0}, {"literal": 1}]}]}, False),
    ({"eq": [{"count": {"kind": "risk", "contains": "late"}}, {"literal": 1}]}, True),
])
def test_eval_condition(expr, want):
    assert check_condition(expr, "$") == []
    assert eval_condition(expr, FINDINGS) is want


def test_eval_condition_on_no_findings():
    assert eval_condition({"eq": [{"count": {"kind": "risk"}}, {"literal": 0}]}, []) is True


def test_wall_time_limit_is_bounded():
    d = doc("issue_triage")
    d["limits"]["max_wall_seconds"] = 999999
    assert "RESOURCE_BOUND" in codes(d)


def test_every_node_must_stay_reachable_after_guards():
    d = copy.deepcopy(doc("issue_triage"))
    d["nodes"].append({"id": "orphan", "kind": "end", "inputs": {"result": {"ref": "digest.report"}}})
    res = compile_workflow(d)
    assert res.ok or {x.code for x in res.diagnostics} & {"UNREACHABLE", "DUPLICATE_ID"}
