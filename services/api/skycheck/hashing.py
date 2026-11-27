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


def canonical_json(value: Any) -> str:
    """Stable JSON: sorted keys, no whitespace, UTF-8, ISO datetimes, Pydantic aware."""
    data = value.model_dump(mode="json") if isinstance(value, BaseModel) else value
    return json.dumps(
        to_jsonable_python(data), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_of(value: Any) -> str:
    return sha256_hex(canonical_json(value))
