"""A small, strict JSON Schema subset validator plus the typed contracts agents must meet.

Supported keywords: type, properties, required, additionalProperties (false only), items,
minItems, maxItems, minLength, maxLength, pattern, enum, minimum, maximum. No $ref, so there are
no remote references and no recursion.
"""

from __future__ import annotations

import re
from typing import Any

_TYPES = {
    "object": dict, "array": list, "string": str, "boolean": bool,
    "integer": int, "number": (int, float),
}
MAX_DEPTH = 8


def validate(value: Any, schema: dict, path: str = "$", depth: int = 0) -> list[tuple[str, str]]:
    """Return a list of (path, message). Empty means valid."""
    if depth > MAX_DEPTH:
        return [(path, "schema nesting too deep")]
    errors: list[tuple[str, str]] = []
    t = schema.get("type")
    if t:
        py = _TYPES[t]
        ok = isinstance(value, py) and not (t in ("integer", "number") and isinstance(value, bool))
        if not ok:
            return [(path, f"expected {t}")]
    if "enum" in schema and value not in schema["enum"]:
        errors.append((path, f"must be one of {schema['enum']}"))
    if isinstance(value, str):
        if len(value) < schema.get("minLength", 0):
            errors.append((path, "too short"))
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            errors.append((path, f"longer than {schema['maxLength']} characters"))
        if "pattern" in schema and not re.fullmatch(schema["pattern"], value):
            errors.append((path, "does not match the required pattern"))
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            errors.append((path, f"below {schema['minimum']}"))
        if "maximum" in schema and value > schema["maximum"]:
            errors.append((path, f"above {schema['maximum']}"))
    if isinstance(value, list):
        if len(value) < schema.get("minItems", 0):
            errors.append((path, f"needs at least {schema['minItems']} items"))
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            errors.append((path, f"more than {schema['maxItems']} items"))
        if "items" in schema:
            for i, item in enumerate(value):
                errors += validate(item, schema["items"], f"{path}[{i}]", depth + 1)
    if isinstance(value, dict):
        props = schema.get("properties", {})
        for key in schema.get("required", []):
            if key not in value:
                errors.append((f"{path}.{key}", "required field missing"))
        if schema.get("additionalProperties") is False:
            for key in value:
                if key not in props:
                    errors.append((f"{path}.{key}", "field is not part of the contract"))
        for key, sub in props.items():
            if key in value:
                errors += validate(value[key], sub, f"{path}.{key}", depth + 1)
    return errors


_ID = {"type": "string", "pattern": r"[A-Za-z0-9_.#:\-]{1,80}"}
_TEXT = {"type": "string", "minLength": 1, "maxLength": 600}

TOOL_REQUEST = {
    "type": "object", "additionalProperties": False, "required": ["tool", "args"],
    "properties": {"tool": {"type": "string", "maxLength": 64}, "args": {"type": "object"}},
}

TASK_SPEC = {
    "type": "object", "additionalProperties": False,
    "required": ["id", "objective", "input_refs", "agent_role", "declared_tool_ids", "max_steps",
                 "output_schema_id"],
    "properties": {
        "id": {"type": "string", "pattern": r"t[0-9]{1,2}"},
        "objective": {"type": "string", "minLength": 3, "maxLength": 300},
        "input_refs": {"type": "array", "maxItems": 4, "items": _ID},
        "agent_role": {"type": "string", "maxLength": 32},
        "declared_tool_ids": {"type": "array", "maxItems": 4, "items": {"type": "string", "maxLength": 64}},
        "max_steps": {"type": "integer", "minimum": 1, "maximum": 4},
        "output_schema_id": {"type": "string", "enum": ["Finding"]},
    },
}

PLAN = {
    "type": "object", "additionalProperties": False, "required": ["tasks"],
    "properties": {"tasks": {"type": "array", "minItems": 1, "maxItems": 8, "items": TASK_SPEC},
                   "tool_requests": {"type": "array", "maxItems": 4, "items": TOOL_REQUEST}},
}

FINDING = {
    "type": "object", "additionalProperties": False, "required": ["task_id", "points"],
    "properties": {
        "task_id": {"type": "string", "maxLength": 8},
        "points": {"type": "array", "minItems": 0, "maxItems": 8, "items": {
            "type": "object", "additionalProperties": False, "required": ["kind", "text", "evidence"],
            "properties": {
                "kind": {"type": "string", "enum": ["decision", "risk", "action", "date", "fact"]},
                "text": _TEXT,
                "evidence": {"type": "array", "minItems": 1, "maxItems": 4, "items": _ID},
            }}},
        "flags": {"type": "array", "maxItems": 4, "items": {"type": "string", "maxLength": 300}},
        "tool_requests": {"type": "array", "maxItems": 4, "items": TOOL_REQUEST},
    },
}

REPORT = {
    "type": "object", "additionalProperties": False, "required": ["title", "sections", "limitations"],
    "properties": {
        "title": {"type": "string", "minLength": 3, "maxLength": 120},
        "sections": {"type": "array", "minItems": 0, "maxItems": 6, "items": {
            "type": "object", "additionalProperties": False, "required": ["heading", "claims"],
            "properties": {
                "heading": {"type": "string", "minLength": 1, "maxLength": 80},
                "claims": {"type": "array", "minItems": 1, "maxItems": 12, "items": {
                    "type": "object", "additionalProperties": False, "required": ["text", "evidence"],
                    "properties": {"text": _TEXT,
                                   "evidence": {"type": "array", "minItems": 1, "maxItems": 4,
                                                "items": _ID}}}},
            }}},
        "limitations": {"type": "array", "maxItems": 6, "items": {"type": "string", "maxLength": 300}},
    },
}

REVIEW = {
    "type": "object", "additionalProperties": False, "required": ["verdict", "report", "issues"],
    "properties": {
        "verdict": {"type": "string", "enum": ["accept", "revise"]},
        "report": REPORT,
        "issues": {"type": "array", "maxItems": 8, "items": {"type": "string", "maxLength": 300}},
    },
}

SINGLE = {
    "type": "object", "additionalProperties": False, "required": ["report"],
    "properties": {"report": REPORT,
                   "tool_requests": {"type": "array", "maxItems": 4, "items": TOOL_REQUEST}},
}

BY_ROLE = {"planner": PLAN, "worker": FINDING, "reviewer": REVIEW, "single": SINGLE}
