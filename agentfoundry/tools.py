"""Tool registry (plan capability C08) and the pure read tools.

Only bundled tools exist; nothing a model writes can register a new one. Each tool version has an
immutable id, an effect class, typed node ports, a strict argument schema and an adapter
("builtin" or "mcp"). Read tools resolve opaque artifact ids, never paths or URLs.
"""

from __future__ import annotations

import enum
import json
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

from agentfoundry.canonical import digest

MAX_RESULT_BYTES = 32 * 1024
MAX_ROWS = 400


class EffectClass(enum.Enum):
    PURE_READ = "PURE_READ"
    OWNED_WRITE = "OWNED_WRITE"


@dataclass(frozen=True)
class ToolSpec:
    tool_id: str
    version: str
    effect: EffectClass
    description: str
    args_schema: dict
    node_inputs: dict[str, str] = field(default_factory=dict)
    node_outputs: dict[str, str] = field(default_factory=dict)
    roles: tuple[str, ...] = ("operator",)
    adapter: str = "builtin"

    @property
    def schema_digest(self) -> str:
        return digest(self.args_schema)

    def as_dict(self) -> dict[str, Any]:
        return {"tool_id": self.tool_id, "version": self.version, "effect": self.effect.value,
                "description": self.description, "args_schema": self.args_schema, "adapter": self.adapter,
                "schema_digest": self.schema_digest, "roles": list(self.roles)}


ARTIFACT_ID = {"type": "string", "pattern": r"a_[0-9a-f]{12}"}

GLOSSARY_ARGS = {"type": "object", "additionalProperties": False, "required": ["term"],
                 "properties": {"term": {"type": "string", "minLength": 1, "maxLength": 40}}}
WORD_STATS_ARGS = {"type": "object", "additionalProperties": False, "required": ["text"],
                   "properties": {"text": {"type": "string", "minLength": 1, "maxLength": 4000}}}

REGISTRY: dict[str, ToolSpec] = {
    "read_note": ToolSpec(
        "read_note", "1", EffectClass.PURE_READ,
        "Read one imported artifact by its id. Text notes come back as numbered passages; JSON "
        "datasets come back as one passage per record.",
        {"type": "object", "additionalProperties": False, "required": ["artifact_id"],
         "properties": {"artifact_id": ARTIFACT_ID}},
    ),
    "search_notes": ToolSpec(
        "search_notes", "1", EffectClass.PURE_READ,
        "Search the run's imported artifacts. Deterministic term scoring, stable tie-break.",
        {"type": "object", "additionalProperties": False, "required": ["query"],
         "properties": {"query": {"type": "string", "minLength": 1, "maxLength": 200},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 5}}},
    ),
    "check_rows": ToolSpec(
        "check_rows", "1", EffectClass.PURE_READ,
        "Profile a JSON dataset: missing values, negative amounts, duplicate keys and bad dates. "
        "Every violation names the record passages it came from.",
        {"type": "object", "additionalProperties": False, "required": ["artifact_id"],
         "properties": {"artifact_id": ARTIFACT_ID}},
    ),
    "calc": ToolSpec(
        "calc", "1", EffectClass.PURE_READ,
        "Bounded arithmetic over one numeric field of a JSON dataset: count, sum, mean, min, max.",
        {"type": "object", "additionalProperties": False, "required": ["artifact_id", "field", "op"],
         "properties": {"artifact_id": ARTIFACT_ID,
                        "field": {"type": "string", "pattern": r"[A-Za-z_][A-Za-z0-9_]{0,39}"},
                        "op": {"type": "string", "enum": ["count", "sum", "mean", "min", "max"]}}},
    ),
    "recall_memory": ToolSpec(
        "recall_memory", "1", EffectClass.PURE_READ,
        "Search durable workspace memory saved by an authorised user. Returns snippets with provenance.",
        {"type": "object", "additionalProperties": False, "required": ["query"],
         "properties": {"query": {"type": "string", "minLength": 1, "maxLength": 200},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 5}}},
    ),
    "mcp.glossary_lookup": ToolSpec(
        "mcp.glossary_lookup", "1", EffectClass.PURE_READ,
        "Look up a project term in the bundled read-only glossary (served by the bundled MCP server).",
        GLOSSARY_ARGS, adapter="mcp",
    ),
    "mcp.word_stats": ToolSpec(
        "mcp.word_stats", "1", EffectClass.PURE_READ,
        "Count words, sentences and long words in a text (served by the bundled MCP server).",
        WORD_STATS_ARGS, adapter="mcp",
    ),
    "publish_report": ToolSpec(
        "publish_report", "1", EffectClass.OWNED_WRITE,
        "Publish an approved report into the workspace's own output folder. Server picks the path.",
        {"type": "object", "additionalProperties": False, "required": ["name", "report_sha256"],
         "properties": {"name": {"type": "string", "pattern": r"[a-z0-9][a-z0-9-]{0,47}"},
                        "report_sha256": {"type": "string", "pattern": r"[0-9a-f]{64}"}}},
        node_inputs={"report": "Report", "name": "string"},
        node_outputs={"report_ref": "ReportRef"},
        roles=("operator",),
    ),
}

READ_TOOLS = sorted(t for t, s in REGISTRY.items() if s.effect is EffectClass.PURE_READ)

_WORD = re.compile(r"[a-z0-9]+")
_STOP = {"the", "a", "an", "and", "or", "of", "to", "in", "on", "for", "is", "be", "with", "from",
         "this", "that", "it", "as", "at", "by", "we", "our", "are", "was", "will"}
_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}([T ][0-9:.]+Z?)?")


# ----- passages ----------------------------------------------------------------------------------
def load_records(text: str) -> list[dict] | None:
    """A JSON dataset is a list of objects, or {"rows": [...]}. Anything else is not one."""
    stripped = text.lstrip()
    if not stripped.startswith(("[", "{")):
        return None
    try:
        value = json.loads(text)
    except ValueError:
        return None
    if isinstance(value, dict) and isinstance(value.get("rows"), list):
        value = value["rows"]
    if isinstance(value, list) and value and all(isinstance(r, dict) for r in value):
        return value[:MAX_ROWS]
    return None


def looks_like_json(text: str) -> bool:
    return text.lstrip().startswith(("[", "{"))


def split_passages(artifact_id: str, text: str) -> list[dict[str, str]]:
    """Number the passages of an artifact. Passage ids look like a_1234abcd5678#3.

    Text notes: one passage per non-empty, non-heading line. JSON datasets: one passage per record,
    written as compact JSON with sorted keys so the same record always reads the same.
    """
    records = load_records(text)
    if records is not None:
        return [{"id": f"{artifact_id}#{i + 1}",
                 "text": json.dumps(r, sort_keys=True, ensure_ascii=False, separators=(", ", ": "))[:600]}
                for i, r in enumerate(records)]
    out = []
    for line in text.splitlines():
        clean = line.strip().lstrip("-*").strip()
        if not clean or clean.startswith("#"):
            continue
        out.append({"id": f"{artifact_id}#{len(out) + 1}", "text": clean[:600]})
    return out


def note_title(text: str, fallback: str) -> str:
    records = load_records(text)
    if records is not None:
        return fallback
    for line in text.splitlines():
        if line.strip().startswith("#"):
            return line.strip().lstrip("#").strip()[:80] or fallback
    return fallback


def terms(text: str) -> list[str]:
    return [w for w in _WORD.findall(text.lower()) if w not in _STOP and len(w) > 2]


def search(passages: list[dict[str, Any]], query: str, limit: int) -> list[dict[str, Any]]:
    q = set(terms(query))
    scored = []
    for p in passages:
        words = terms(p["text"])
        score = sum(1 for w in words if w in q)
        if score:
            scored.append((-score, p["id"], p))
    scored.sort(key=lambda x: (x[0], x[1]))
    return [{"id": p["id"], "score": -s, "text": p["text"][:300]} for s, _, p in scored[:limit]]


# ----- dataset tools -------------------------------------------------------------------------------
def _number(value: Any) -> Decimal | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return Decimal(str(value))
    if isinstance(value, str) and re.fullmatch(r"-?\d+(\.\d+)?", value.strip()):
        try:
            return Decimal(value.strip())
        except InvalidOperation:
            return None
    return None


_AMOUNT_WORDS = ("amount", "total", "price", "qty", "quantity", "cost")


def _is_key_field(f: str) -> bool:
    return f in ("id", "email", "sku") or (f.endswith("_id") and f not in ("parent_id", "customer_id", "user_id"))


def check_rows(artifact_id: str, text: str) -> dict[str, Any]:
    """Deterministic data-quality profile. Each violation lists up to 4 record passage ids."""
    records = load_records(text)
    if records is None:
        reason = "not valid JSON" if looks_like_json(text) else "not a JSON dataset"
        return {"artifact_id": artifact_id, "rows": 0, "error": reason, "violations": []}
    fields = sorted({k for r in records for k in r})
    violations: list[dict[str, Any]] = []

    def add(rule: str, fname: str, idxs: list[int], note: str) -> None:
        if idxs:
            violations.append({"rule": rule, "field": fname, "count": len(idxs), "note": note,
                               "rows": [f"{artifact_id}#{i + 1}" for i in idxs[:4]]})

    for f in fields:
        missing = [i for i, r in enumerate(records) if r.get(f) in (None, "")]
        add("missing_value", f, missing, f"{len(missing)} of {len(records)} records have no {f}")
        if any(k in f for k in _AMOUNT_WORDS):
            nums = [(i, _number(r.get(f))) for i, r in enumerate(records)]
            neg = [i for i, v in nums if v is not None and v < 0]
            add("negative_amount", f, neg, f"{len(neg)} records have a negative {f}")
        if _is_key_field(f):
            seen: set[str] = set()
            dups = []
            for i, r in enumerate(records):
                v = r.get(f)
                if v in (None, ""):
                    continue
                key = str(v).strip().lower()
                if key in seen:
                    dups.append(i)
                seen.add(key)
            add("duplicate_key", f, dups, f"{len(dups)} records repeat an earlier {f}")
        if f.endswith("_at") or f.endswith("date"):
            bad = [i for i, r in enumerate(records) if r.get(f) not in (None, "")
                   and not _ISO_DATE.fullmatch(str(r.get(f)))]
            add("bad_date", f, bad, f"{len(bad)} records have a {f} that is not an ISO date")
    return {"artifact_id": artifact_id, "rows": len(records), "fields": fields[:40],
            "violations": violations[:24]}


def calc(artifact_id: str, text: str, field_name: str, op: str) -> dict[str, Any]:
    records = load_records(text)
    if records is None:
        return {"artifact_id": artifact_id, "error": "not a JSON dataset"}
    values = [v for v in (_number(r.get(field_name)) for r in records) if v is not None]
    result: Decimal | int | None
    if op == "count":
        result = len(values)
    elif not values:
        result = None
    elif op == "sum":
        result = sum(values, Decimal(0))
    elif op == "mean":
        result = (sum(values, Decimal(0)) / len(values)).quantize(Decimal("0.01"))
    elif op == "min":
        result = min(values)
    else:
        result = max(values)
    return {"artifact_id": artifact_id, "field": field_name, "op": op, "n": len(values),
            "value": str(result) if result is not None else None}


def glossary_entries() -> dict[str, str]:
    from importlib import resources
    return json.loads(resources.files("agentfoundry").joinpath("fixtures/glossary.json").read_text())


def word_stats(text: str) -> dict[str, int]:
    words = re.findall(r"[A-Za-z0-9']+", text)
    sentences = [s for s in re.split(r"[.!?]+", text) if s.strip()]
    return {"words": len(words), "sentences": len(sentences), "long_words": sum(len(w) >= 9 for w in words)}
