"""Typed workflow compiler (plan capability C03).

A workflow is a JSON document of typed nodes. Edges come from input bindings: an input either
references an earlier node's output port ("node.port") or is a literal. Nothing is evaluated.
The compiler checks the document, resolves references, sorts the graph (Kahn), propagates
types, bounds the worst-case expansion, and emits a canonical IR with a SHA-256 digest.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Any

from agentfoundry import COMPILER_VERSION
from agentfoundry.canonical import CanonicalError, digest, strict_loads
from agentfoundry.tools import REGISTRY, EffectClass

SCHEMA_VERSION = 1
DEFAULT_LIMITS = {"max_steps": 64, "max_tokens": 32768, "max_branches": 8, "max_wall_seconds": 600}
HARD_LIMITS = {"max_steps": 64, "max_tokens": 32768, "max_branches": 8, "max_wall_seconds": 3600}
ANY = "any"

# kind -> (input port types, output port types). Tool nodes take theirs from the registry,
# start takes its outputs from the workflow inputs.
SIGNATURES: dict[str, tuple[dict[str, str], dict[str, str]]] = {
    "start": ({}, {}),
    "planner": ({"goal": "string", "notes": "artifact_set"}, {"tasks": "TaskSpec[]"}),
    "foreach": ({"items": "TaskSpec[]", "notes": "artifact_set"}, {"results": "Finding*"}),
    "join": ({"items": "Finding*"}, {"items": "Finding[]"}),
    "reviewer": ({"goal": "string", "findings": "Finding[]"}, {"report": "Report"}),
    "agent": ({"goal": "string", "notes": "artifact_set"}, {"report": "Report"}),
    "approval": ({"report": "Report"}, {"report": "Report"}),
    "condition": ({"findings": "Finding[]"}, {"passed": "boolean", "reason": "string"}),
    "merge": ({"goal": "string", "findings": "Finding[]"}, {"report": "Report"}),
    "tool": ({}, {}),
    "end": ({"result": ANY}, {}),
}
MODEL_KINDS = {"planner", "foreach", "reviewer", "agent"}
NODE_FIELDS = {"id", "kind", "inputs", "config", "label", "when"}
DOC_FIELDS = {"schema_version", "name", "description", "inputs", "limits", "nodes"}
CONFIG_FIELDS = {
    "start": set(),
    "planner": {"max_tasks", "worker_tools", "max_output_tokens"},
    "foreach": {"max", "body", "max_output_tokens"},
    "join": set(),
    "reviewer": {"max_revisions", "max_output_tokens"},
    "agent": {"max_output_tokens"},
    "approval": {"tool", "expires_minutes"},
    "condition": {"expr"},
    "merge": {"title"},
    "tool": {"tool"},
    "end": set(),
}
INPUT_TYPES = {"string", "artifact_set"}

# Condition expressions are a tiny typed AST, never evaluated as code. Terms count finding points.
COND_OPS = {"and", "or", "not", "eq", "ne", "lt", "le", "gt", "ge"}
COUNT_FIELDS = {"kind", "contains", "flagged"}
POINT_KINDS = {"decision", "risk", "action", "date"}
MAX_COND_DEPTH = 6


def check_condition(expr: Any, path: str, depth: int = 0) -> list[tuple[str, str]]:
    """Validate a condition expression. Returns (path, message) pairs."""
    if depth > MAX_COND_DEPTH:
        return [(path, f"expression nests deeper than {MAX_COND_DEPTH}")]
    if not isinstance(expr, dict) or len(expr) != 1:
        return [(path, "each expression is an object with exactly one operator")]
    op, arg = next(iter(expr.items()))
    if op in ("and", "or"):
        if not isinstance(arg, list) or not 1 <= len(arg) <= 8:
            return [(f"{path}.{op}", "needs a list of 1 to 8 expressions")]
        return [e for i, a in enumerate(arg) for e in check_condition(a, f"{path}.{op}[{i}]", depth + 1)]
    if op == "not":
        return check_condition(arg, f"{path}.not", depth + 1)
    if op in COND_OPS:
        if not isinstance(arg, list) or len(arg) != 2:
            return [(f"{path}.{op}", "compares exactly two terms")]
        return [e for i, a in enumerate(arg) for e in _check_term(a, f"{path}.{op}[{i}]")]
    return [(path, f"unknown operator {op!r}; use one of {sorted(COND_OPS)}")]


def _check_term(term: Any, path: str) -> list[tuple[str, str]]:
    if isinstance(term, dict) and set(term) == {"literal"}:
        v = term["literal"]
        if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= 10000:
            return [(path, "literal must be an integer from 0 to 10000")]
        return []
    if isinstance(term, dict) and set(term) == {"count"} and isinstance(term["count"], dict):
        out = []
        for k, v in term["count"].items():
            if k not in COUNT_FIELDS:
                out.append((f"{path}.count.{k}", f"count filters are {sorted(COUNT_FIELDS)}"))
            elif k == "kind" and v not in POINT_KINDS:
                out.append((f"{path}.count.kind", f"kind must be one of {sorted(POINT_KINDS)}"))
            elif k == "contains" and (not isinstance(v, str) or not 1 <= len(v) <= 60):
                out.append((f"{path}.count.contains", "contains must be 1 to 60 characters"))
            elif k == "flagged" and not isinstance(v, bool):
                out.append((f"{path}.count.flagged", "flagged must be true or false"))
        return out
    return [(path, "a term is {\"literal\": n} or {\"count\": {...}}")]


def eval_condition(expr: dict, findings: list[dict]) -> bool:
    """Evaluate a validated expression over findings. Pure and deterministic."""
    op, arg = next(iter(expr.items()))
    if op == "and":
        return all(eval_condition(a, findings) for a in arg)
    if op == "or":
        return any(eval_condition(a, findings) for a in arg)
    if op == "not":
        return not eval_condition(arg, findings)
    a, b = (_eval_term(t, findings) for t in arg)
    return {"eq": a == b, "ne": a != b, "lt": a < b, "le": a <= b, "gt": a > b, "ge": a >= b}[op]


def _eval_term(term: dict, findings: list[dict]) -> int:
    if "literal" in term:
        return int(term["literal"])
    f = term["count"]
    if f.get("flagged") is True:
        return sum(len(x.get("flags", [])) for x in findings)
    n = 0
    for x in findings:
        for p in x.get("points", []):
            if "kind" in f and p.get("kind") != f["kind"]:
                continue
            if "contains" in f and f["contains"].lower() not in p.get("text", "").lower():
                continue
            n += 1
    return n


@dataclass
class Diagnostic:
    code: str
    path: str
    message: str

    def as_dict(self) -> dict[str, str]:
        return {"code": self.code, "path": self.path, "message": self.message}

    def __str__(self) -> str:
        return f"{self.code:<20} {self.path:<28} {self.message}"


@dataclass
class CompileResult:
    ok: bool
    diagnostics: list[Diagnostic] = field(default_factory=list)
    ir: dict[str, Any] | None = None
    source_digest: str | None = None
    canonical: dict[str, Any] | None = None


def _literal_type(value: Any) -> str | None:
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, str):
        return "string"
    if isinstance(value, int):
        return "integer"
    return None


def compile_workflow(source: str | bytes | dict) -> CompileResult:
    diags: list[Diagnostic] = []

    def err(code: str, path: str, msg: str) -> None:
        diags.append(Diagnostic(code, path, msg))

    if isinstance(source, (str, bytes)):
        try:
            doc = strict_loads(source)
        except (CanonicalError, ValueError) as exc:
            return CompileResult(False, [Diagnostic("SCHEMA", "$", f"not valid JSON: {exc}")])
    else:
        doc = source
    if not isinstance(doc, dict):
        return CompileResult(False, [Diagnostic("SCHEMA", "$", "workflow must be a JSON object")])

    for key in doc:
        if key not in DOC_FIELDS:
            err("UNKNOWN_FIELD", f"$.{key}", "field is not part of schema_version 1")
    if doc.get("schema_version") != SCHEMA_VERSION:
        err("SCHEMA", "$.schema_version", f"only schema_version {SCHEMA_VERSION} is supported")
    name = doc.get("name")
    if not isinstance(name, str) or not name:
        err("SCHEMA", "$.name", "workflow needs a name")
    wf_inputs = doc.get("inputs", {})
    if not isinstance(wf_inputs, dict):
        err("SCHEMA", "$.inputs", "inputs must be an object")
        wf_inputs = {}
    for k, t in wf_inputs.items():
        if t not in INPUT_TYPES:
            err("PORT_TYPE", f"$.inputs.{k}", f"input type must be one of {sorted(INPUT_TYPES)}")
    limits = dict(DEFAULT_LIMITS)
    raw_limits = doc.get("limits", {})
    if not isinstance(raw_limits, dict):
        err("SCHEMA", "$.limits", "limits must be an object")
        raw_limits = {}
    for k, v in raw_limits.items():
        if k not in HARD_LIMITS:
            err("UNKNOWN_FIELD", f"$.limits.{k}", "unknown limit")
        elif not isinstance(v, int) or isinstance(v, bool) or v < 1 or v > HARD_LIMITS[k]:
            err("RESOURCE_BOUND", f"$.limits.{k}", f"must be an integer from 1 to {HARD_LIMITS[k]}")
        else:
            limits[k] = v

    nodes_raw = doc.get("nodes")
    if not isinstance(nodes_raw, list) or not nodes_raw:
        err("SCHEMA", "$.nodes", "nodes must be a non-empty list")
        return CompileResult(False, diags)
    if len(nodes_raw) > 100:
        err("RESOURCE_BOUND", "$.nodes", "more than 100 nodes")

    nodes: dict[str, dict] = {}
    for i, node in enumerate(nodes_raw):
        p = f"$.nodes[{i}]"
        if not isinstance(node, dict):
            err("SCHEMA", p, "node must be an object")
            continue
        for key in node:
            if key not in NODE_FIELDS:
                err("UNKNOWN_FIELD", f"{p}.{key}", "field is not part of a node")
        nid, kind = node.get("id"), node.get("kind")
        if not isinstance(nid, str) or not nid.replace("_", "").replace("-", "").isalnum() or len(nid) > 40:
            err("SCHEMA", f"{p}.id", "id must be 1-40 letters, digits, '-' or '_'")
            continue
        if nid in nodes:
            err("DUPLICATE_ID", f"{p}.id", f"node id '{nid}' is used twice")
            continue
        if kind not in SIGNATURES:
            err("UNKNOWN_KIND", f"{p}.kind", f"unknown node kind {kind!r}")
            continue
        config = node.get("config", {})
        if not isinstance(config, dict):
            err("SCHEMA", f"{p}.config", "config must be an object")
            config = {}
        for key in config:
            if key not in CONFIG_FIELDS[kind]:
                err("UNKNOWN_FIELD", f"{p}.config.{key}", f"not a {kind} option")
        inputs = node.get("inputs", {})
        if not isinstance(inputs, dict):
            err("SCHEMA", f"{p}.inputs", "inputs must be an object")
            inputs = {}
        when = node.get("when")
        if when is not None and (not isinstance(when, dict) or set(when) != {"ref", "is"}
                                 or not isinstance(when.get("ref"), str) or not isinstance(when.get("is"), bool)):
            err("GUARD_INVALID", f"{p}.when", "when must be {\"ref\": \"cond.passed\", \"is\": true|false}")
            when = None
        nodes[nid] = {"id": nid, "kind": kind, "config": config, "inputs": inputs, "path": p, "when": when}

    starts = [n for n in nodes.values() if n["kind"] == "start"]
    if len(starts) != 1:
        err("START_COUNT", "$.nodes", f"exactly one start node required, found {len(starts)}")

    # Port signatures.
    for n in nodes.values():
        kind, cfg = n["kind"], n["config"]
        ins, outs = (dict(x) for x in SIGNATURES[kind])
        if kind == "start":
            outs = dict(wf_inputs)
        if kind == "tool":
            spec = REGISTRY.get(cfg.get("tool", ""))
            if spec is None:
                err("EFFECT_POLICY", f"{n['path']}.config.tool", f"tool {cfg.get('tool')!r} is not registered")
            else:
                ins, outs = dict(spec.node_inputs), dict(spec.node_outputs)
        n["in_types"], n["out_types"] = ins, outs

    # Resolve bindings and build edges.
    preds: dict[str, set[str]] = {nid: set() for nid in nodes}
    for n in nodes.values():
        bound = {}
        for port, binding in n["inputs"].items():
            bp = f"{n['path']}.inputs.{port}"
            if port not in n["in_types"]:
                err("PORT_TYPE", bp, f"{n['kind']} has no input port '{port}'")
                continue
            if not isinstance(binding, dict) or len(binding) != 1 or next(iter(binding)) not in ("ref", "literal"):
                err("SCHEMA", bp, "binding must be {\"ref\": \"node.port\"} or {\"literal\": value}")
                continue
            if "literal" in binding:
                lt = _literal_type(binding["literal"])
                want = n["in_types"][port]
                if lt is None or (want != ANY and lt != want):
                    err("PORT_TYPE", bp, f"literal of type {lt} cannot bind to {want}")
                    continue
                bound[port] = {"literal": binding["literal"], "type": lt}
                continue
            ref = binding["ref"]
            if not isinstance(ref, str) or ref.count(".") != 1:
                err("UNBOUND_INPUT", bp, "ref must look like 'node.port'")
                continue
            src, sport = ref.split(".")
            if src not in nodes:
                err("UNBOUND_INPUT", bp, f"ref points at unknown node '{src}'")
                continue
            if src == n["id"]:
                err("GRAPH_CYCLE", bp, "node references its own output")
                continue
            st = nodes[src]["out_types"].get(sport)
            if st is None:
                err("UNBOUND_INPUT", bp, f"node '{src}' has no output port '{sport}'")
                continue
            want = n["in_types"][port]
            preds[n["id"]].add(src)
            if want != ANY and st != want:
                hint = " (fan-out results need a join first)" if st.endswith("*") else ""
                err("PORT_TYPE", bp, f"'{ref}' is {st}, but {port} needs {want}{hint}")
                continue
            bound[port] = {"ref": ref, "type": st}
        for port in n["in_types"]:
            if port not in n["inputs"]:
                err("UNBOUND_INPUT", f"{n['path']}.inputs.{port}", f"required input '{port}' is not bound")
        n["bound"] = bound
        if n["when"] is not None:
            gp = f"{n['path']}.when"
            src, _, sport = n["when"]["ref"].partition(".")
            if n["kind"] == "start":
                err("GUARD_INVALID", gp, "the start node cannot be guarded")
            elif src == n["id"]:
                err("GRAPH_CYCLE", gp, "node guards itself")
            elif src not in nodes or nodes[src]["kind"] != "condition" or sport != "passed":
                err("GUARD_INVALID", gp, "when.ref must point at a condition node's 'passed' output")
            else:
                preds[n["id"]].add(src)

    # Kahn topological sort over data-flow edges.
    succs: dict[str, set[str]] = {nid: set() for nid in nodes}
    for nid, ps in preds.items():
        for p in ps:
            succs[p].add(nid)
    indeg = {nid: len(ps) for nid, ps in preds.items()}
    queue = deque(sorted(nid for nid, d in indeg.items() if d == 0))
    order: list[str] = []
    while queue:
        nid = queue.popleft()
        order.append(nid)
        for s in sorted(succs[nid]):
            indeg[s] -= 1
            if indeg[s] == 0:
                queue.append(s)
    if len(order) != len(nodes):
        stuck = set(nodes) - set(order)

        def reaches_self(start: str) -> bool:
            seen_, todo_ = set(), list(succs[start])
            while todo_:
                cur_ = todo_.pop()
                if cur_ == start:
                    return True
                if cur_ not in seen_:
                    seen_.add(cur_)
                    todo_.extend(succs[cur_] & stuck)
            return False

        in_cycle = sorted(x for x in stuck if reaches_self(x)) or sorted(stuck)
        err("GRAPH_CYCLE", "$.nodes", f"cycle through: {', '.join(in_cycle)}")

    # Reachability from start.
    if len(starts) == 1:
        seen, todo = set(), [starts[0]["id"]]
        while todo:
            cur = todo.pop()
            if cur in seen:
                continue
            seen.add(cur)
            todo.extend(succs[cur])
        for nid in nodes:
            if nid not in seen:
                err("UNREACHABLE", nodes[nid]["path"], f"node '{nid}' cannot be reached from start")
        if not any(nodes[nid]["kind"] == "end" for nid in seen):
            err("NO_END", "$.nodes", "no end node is reachable from start")

    # Kind-specific rules, bounds and authority.
    est_steps, est_tokens = 0, 0
    for n in nodes.values():
        kind, cfg, p = n["kind"], n["config"], n["path"]
        mot = cfg.get("max_output_tokens", 800)
        if kind in MODEL_KINDS and (not isinstance(mot, int) or isinstance(mot, bool) or not 64 <= mot <= 4096):
            err("RESOURCE_BOUND", f"{p}.config.max_output_tokens", "must be an integer from 64 to 4096")
            mot = 800
        est_steps += 1
        if kind == "planner":
            mt = cfg.get("max_tasks", 4)
            if not isinstance(mt, int) or not 1 <= mt <= limits["max_branches"]:
                err("UNBOUNDED_EXPANSION", f"{p}.config.max_tasks", f"must be 1..{limits['max_branches']}")
            for t in cfg.get("worker_tools", ["read_note"]):
                spec = REGISTRY.get(t)
                if spec is None or spec.effect is not EffectClass.PURE_READ:
                    err("EFFECT_POLICY", f"{p}.config.worker_tools",
                        f"workers may only be given registered read tools; {t!r} is not one")
            est_tokens += 2 * mot
        elif kind == "foreach":
            mx = cfg.get("max")
            if not isinstance(mx, int) or isinstance(mx, bool) or mx < 1:
                err("UNBOUNDED_EXPANSION", f"{p}.config.max", "foreach needs an explicit positive max")
                mx = 0
            elif mx > limits["max_branches"]:
                err("UNBOUNDED_EXPANSION", f"{p}.config.max", f"max {mx} exceeds max_branches {limits['max_branches']}")
            if cfg.get("body") != "worker":
                err("SCHEMA", f"{p}.config.body", "the beta supports body 'worker' only")
            src = n["bound"].get("items", {}).get("ref", "")
            if src and nodes.get(src.split(".")[0], {}).get("kind") == "foreach":
                err("UNBOUNDED_EXPANSION", f"{p}.inputs.items", "nested fan-out is not allowed")
            est_steps += mx
            est_tokens += mx * 2 * 2 * mot  # two model turns per worker, each may need one correction
        elif kind == "reviewer":
            mr = cfg.get("max_revisions", 2)
            if not isinstance(mr, int) or not 0 <= mr <= 2:
                err("UNBOUNDED_EXPANSION", f"{p}.config.max_revisions", "must be 0, 1 or 2")
                mr = 2
            est_tokens += (1 + mr) * 2 * mot
        elif kind == "agent":
            est_tokens += 2 * 2 * mot
        elif kind == "condition":
            for path_, msg in check_condition(cfg.get("expr"), f"{p}.config.expr"):
                err("CONDITION_INVALID", path_, msg)
        elif kind == "merge":
            title = cfg.get("title", "")
            if not isinstance(title, str) or len(title) > 120:
                err("SCHEMA", f"{p}.config.title", "title must be a string of at most 120 characters")
        elif kind == "approval":
            spec = REGISTRY.get(cfg.get("tool", ""))
            if spec is None or spec.effect is not EffectClass.OWNED_WRITE:
                err("EFFECT_POLICY", f"{p}.config.tool", "approval must name a registered write tool")
            em = cfg.get("expires_minutes", 1440)
            if not isinstance(em, int) or not 1 <= em <= 1440:
                err("RESOURCE_BOUND", f"{p}.config.expires_minutes", "must be 1..1440 (24 hours)")
        elif kind == "tool":
            spec = REGISTRY.get(cfg.get("tool", ""))
            if spec is not None and spec.effect is EffectClass.OWNED_WRITE:
                gates = [q for q in preds[n["id"]]
                         if nodes[q]["kind"] == "approval" and nodes[q]["config"].get("tool") == spec.tool_id]
                if not gates:
                    err("EFFECT_POLICY", p, f"write tool '{spec.tool_id}' needs an approval node for it directly before it")
                elif any(b.get("ref", "").split(".")[0] not in gates
                         for port, b in n["bound"].items() if b.get("type") == "Report"):
                    err("EFFECT_POLICY", f"{p}.inputs", "the published report must come from the approval node")
    if est_steps > limits["max_steps"]:
        err("RESOURCE_BOUND", "$.limits.max_steps", f"worst case is {est_steps} steps, limit {limits['max_steps']}")
    if est_tokens > limits["max_tokens"]:
        err("RESOURCE_BOUND", "$.limits.max_tokens", f"worst case is {est_tokens} tokens, limit {limits['max_tokens']}")

    if diags:
        return CompileResult(False, diags)

    canonical = {k: doc[k] for k in DOC_FIELDS if k in doc}
    source_digest = digest(canonical)
    ir_nodes = {}
    for nid in order:
        n = nodes[nid]
        ir_nodes[nid] = {"kind": n["kind"], "config": n["config"], "inputs": n["bound"],
                         "outputs": n["out_types"], "preds": sorted(preds[nid])}
        if n["when"] is not None:
            ir_nodes[nid]["when"] = n["when"]
    ir = {"compiler": COMPILER_VERSION, "name": name, "source_digest": source_digest,
          "inputs": wf_inputs, "limits": limits, "order": order, "nodes": ir_nodes,
          "bounds": {"steps": est_steps, "tokens": est_tokens}}
    ir["digest"] = digest(ir)
    return CompileResult(True, [], ir, source_digest, canonical)
