"""The one canonical JSON for hashing (safety rule 7) and the LLM response cache (AGENTS.md §5).

Decision snapshots, rule de-duplication and the Gemini cache key all use `canonical_json`,
so the same data always gives the same bytes and the same SHA-256.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from pydantic_core import to_jsonable_python


def canonical_json(value: Any) -> str:
    """Stable JSON: sorted keys, no whitespace, UTF-8 kept as is, ISO datetimes.

    Accepts Pydantic models, dataclasses, datetimes and plain JSON values. NaN/Infinity
    are rejected (they are not JSON and would hash differently across tools)."""
    return json.dumps(
        to_jsonable_python(value),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def sha256_hex(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def sha256_of(value: Any) -> str:
    """Kept for existing callers; same as `sha256_hex`."""
    return sha256_hex(value)
