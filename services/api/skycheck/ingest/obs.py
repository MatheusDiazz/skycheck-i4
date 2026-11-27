"""METAR record (aviationweather.gov JSON, as stored in `RawRecord.payload`) -> `StationObs`.

Pure and clock-free: age is filled in by the cycle. No colors, no thresholds. Missing data
stays explicit (rule 2): an absent or unreadable visibility is `None`, an absent sky group is
`sky_reported=False`. CLR/SKC are reported skies (no ceiling), not missing.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any

from skycheck.contracts import StationObs
from skycheck.ingest.source import RawRecord

CEILING_COVERS = frozenset({"BKN", "OVC", "OVX", "VV"})
CLEAR_COVERS = frozenset({"CLR", "SKC", "CAVOK", "NSC", "NCD"})
SKY_COVERS = CEILING_COVERS | CLEAR_COVERS | {"FEW", "SCT"}
_FRACTION = re.compile(r"^(?:(\d+)\s+)?(\d+)/(\d+)$")


def parse_visibility_mi(value: Any) -> float | None:
    """AWC `visib`: 10, "10+", "6+", "1 1/2", "M1/4", "1/2". Unreadable -> None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return float(value) if value >= 0 else None
    if not isinstance(value, str):
        return None
    text = value.strip().upper().rstrip("+")
    if text.startswith("M") or text.startswith("P"):
        text = text[1:]
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        pass
    m = _FRACTION.match(text)
    if m and int(m.group(3)) > 0:
        return int(m.group(1) or 0) + int(m.group(2)) / int(m.group(3))
    return None


def _sky(clouds: Any) -> tuple[bool, int | None]:
    """(sky_reported, ceiling_ft). A BKN/OVC layer without a height is NOT a reported sky."""
    if not isinstance(clouds, list) or not clouds:
        return False, None
    ceilings: list[int] = []
    for layer in clouds:
        if not isinstance(layer, dict):
            return False, None
        cover = layer.get("cover")
        if not isinstance(cover, str) or cover.upper() not in SKY_COVERS:
            return False, None
        cover = cover.upper()
        base = layer.get("base")
        if cover in CEILING_COVERS or cover in ("FEW", "SCT"):  # a layer needs its height
            if isinstance(base, bool) or not isinstance(base, int | float):
                return False, None
            if cover in CEILING_COVERS:
                ceilings.append(int(base))
    return True, (min(ceilings) if ceilings else None)


def missing_obs(icao: str, *, raw: RawRecord | None = None) -> StationObs:
    return StationObs(
        icao=icao,
        missing=True,
        raw_text=None,
        raw_ref=raw.ref if raw else None,
    )


def obs_from_record(icao: str, rec: RawRecord) -> StationObs:
    """Parse one METAR record. Anything unreadable -> `missing=True` (keeps the evidence)."""
    try:
        data = json.loads(rec.payload)
    except json.JSONDecodeError:
        return StationObs(icao=icao, missing=True, raw_text=rec.payload[:500], raw_ref=rec.ref)
    if not isinstance(data, dict):
        return StationObs(icao=icao, missing=True, raw_text=rec.payload[:500], raw_ref=rec.ref)
    raw_ob = data.get("rawOb")
    wx = data.get("wxString")
    present = wx.split() if isinstance(wx, str) else []
    sky_reported, ceiling = _sky(data.get("clouds"))
    return StationObs(
        icao=icao,
        missing=False,
        observed_at=rec.observed_at,
        visibility_mi=parse_visibility_mi(data.get("visib")),
        ceiling_ft=ceiling,
        sky_reported=sky_reported,
        present_weather=present,
        raw_text=raw_ob if isinstance(raw_ob, str) else rec.payload,
        raw_ref=rec.ref,
    )


def latest_obs(icao: str, records: list[RawRecord], at: datetime | None = None) -> StationObs:
    """Newest METAR for `icao` among `records` (refs look like `metar:KLAL:202611260753Z`)."""
    mine = [r for r in records if r.feed == "metar" and r.ref.split(":")[1:2] == [icao]]
    if at is not None:
        mine = [r for r in mine if r.observed_at <= at]
    if not mine:
        return missing_obs(icao)
    newest = max(mine, key=lambda r: r.observed_at)
    return obs_from_record(icao, newest)
