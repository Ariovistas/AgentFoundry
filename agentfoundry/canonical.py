"""Canonical JSON and digests.

Canonical form: UTF-8, object keys sorted, no insignificant whitespace, lists kept in order.
Duplicate keys and non-finite numbers are rejected rather than silently fixed.
"""

from __future__ import annotations

import hashlib
import json
import math
import unicodedata
from typing import Any


class CanonicalError(ValueError):
    pass


def _reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise CanonicalError(f"duplicate key: {key!r}")
        out[key] = value
    return out


def _reject_constant(name: str) -> Any:
    raise CanonicalError(f"non-finite number: {name}")


def strict_loads(text: str | bytes) -> Any:
    """Parse JSON, rejecting duplicate keys, NaN and Infinity."""
    if isinstance(text, bytes):
        text = text.decode("utf-8")
    return json.loads(text, object_pairs_hook=_reject_duplicates, parse_constant=_reject_constant)


def _check(value: Any) -> Any:
    if isinstance(value, float) and not math.isfinite(value):
        raise CanonicalError("non-finite number")
    if isinstance(value, str):
        return unicodedata.normalize("NFC", value)
    if isinstance(value, dict):
        return {unicodedata.normalize("NFC", str(k)): _check(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_check(v) for v in value]
    return value


def canonical_bytes(value: Any) -> bytes:
    return json.dumps(_check(value), sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False).encode("utf-8")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def digest(value: Any) -> str:
    return sha256_bytes(canonical_bytes(value))
