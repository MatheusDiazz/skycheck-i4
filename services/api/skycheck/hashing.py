"""Canonical JSON + SHA-256: the ONE implementation (decision snapshots, LLM cache, evidence).

Safety rule 7 needs a stable hash of exactly what was shown; the briefing cache (AGENTS.md
§5) needs the same stable bytes for the same facts. Both use `canonical_json`.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from pydantic import BaseModel
from pydantic_core import to_jsonable_python


def _legacy_shape(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Fields added after M4 are left out of the canonical JSON while they are empty, so a
    snapshot stored before them (no `alternative`, no `flight.approved_alternative`) still
    hashes to the digest stored with its decision (safety rule 7). Filled fields are hashed."""
    out = dict(snapshot)
    if out.get("alternative") is None:
        out.pop("alternative", None)
    flight = out.get("flight")
    if isinstance(flight, dict) and flight.get("approved_alternative") is None:
        out["flight"] = {k: v for k, v in flight.items() if k != "approved_alternative"}
    return out


def canonical_json(value: Any) -> str:
    """Stable JSON: sorted keys, no whitespace, UTF-8, ISO datetimes, Pydantic aware."""
    data = value.model_dump(mode="json") if isinstance(value, BaseModel) else value
    from skycheck.contracts import DecisionSnapshot  # local: contracts must not import us

    if isinstance(value, DecisionSnapshot):
        data = _legacy_shape(data)
    return json.dumps(
        to_jsonable_python(data), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_of(value: Any) -> str:
    return sha256_hex(canonical_json(value))
