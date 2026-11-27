"""PIREPs -> code-decided ``PIREP_MOD_PLUS`` hits and facts (spec step 8, M8).

The reader (:mod:`skycheck.llm.pirep_reader`) only turns text into validated fields. This
module decides, in code, whether a validated report raises a segment:

* status ``ok`` from the reader (validated and NOT injection-suspected), AND
* hazard in :data:`APPLY_HAZARDS` with severity moderate, severe or extreme; thunderstorm and
  wind shear count at any severity (PIREPs have no intensity scale for them), AND
* reported at or below ``PIREP_MAX_ALT`` (an unreported altitude counts: DURD / DURC reports
  are made near the ground), AND
* no older than ``PIREP_MAX_AGE`` at ``valid_at`` and not from the future, AND
* within ``PIREP_RADIUS`` of the segment line.

Then the segment gets a **yellow** ``PIREP_MOD_PLUS`` RuleHit (all thresholds TEAM DEMO
SETTING). The hits go into ``SegmentInputs.extra_hits``, where ``rules.combine`` takes the
max severity: a PIREP can only make a segment more cautious, never less (rule 3).

Flagged (injection suspected) and dropped (invalid) reports produce no hit and no fact; their
``PirepView.reason`` says why. Facts are built from **validated fields only**: the raw report
text never appears in a Fact, a RuleHit or a reason, so it can never reach the briefing.
"""

from __future__ import annotations

import json
import logging
import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any

from skycheck.contracts import Fact, PirepExtraction, PirepView, RuleHit
from skycheck.core import fact_ids, geo
from skycheck.core.thresholds import (
    FUTURE_AGE_TOLERANCE_S,
    PIREP_MAX_AGE,
    PIREP_MAX_ALT,
    PIREP_RADIUS,
)
from skycheck.llm.facts import hhmmz
from skycheck.llm.gemini import LLMProvider, ResponseCache
from skycheck.llm.pirep_reader import (
    KNOWN_IDENTS,
    ReaderResult,
    in_pirep_area,
    injection_heuristic,
    read_pirep,
)

log = logging.getLogger("skycheck.llm.pireps")

RULE_ID = "PIREP_MOD_PLUS"
UNREADABLE_RULE_ID = "PIREP_UNREADABLE"
#: ReaderResult.reason prefixes for a reader/provider ERROR (timeout, connection, quota ...),
#: as opposed to output that arrived but failed validation.
_READER_ERROR_PREFIXES = ("reader unavailable", "reader error", "assessment error")
MOD_PLUS: frozenset[str] = frozenset({"moderate", "severe", "extreme"})
APPLY_HAZARDS: frozenset[str] = frozenset(
    {"turbulence", "icing", "wind_shear", "thunderstorm", "low_visibility", "low_ceiling"}
)
#: No intensity scale in PIREPs for these: any validated report of them counts.
ANY_SEVERITY_HAZARDS: frozenset[str] = frozenset(
    {"thunderstorm", "wind_shear", "low_visibility", "low_ceiling"}
)  # ADR 0012: PIREPs give these no intensity, so any validated report counts
_HAZARD_TEXT = {
    "turbulence": "turbulence",
    "icing": "icing",
    "wind_shear": "wind shear",
    "thunderstorm": "thunderstorm",
    "low_visibility": "low visibility",
    "low_ceiling": "low ceiling",
}
_SAFE_ID = re.compile(r"[^A-Za-z0-9]")

Reader = Callable[[str], ReaderResult]
Line = Sequence[tuple[float, float]]  # (lon, lat), GeoJSON order


@dataclass(frozen=True)
class PirepInput:
    """One PIREP as the feed gave it. ``lat``/``lon`` come from the feed's geometry (decoded
    by NWS from /OV), which is preferred over anything the reader extracts."""

    id: str
    raw_text: str
    observed_at: datetime
    raw_ref: str | None = None
    lat: float | None = None
    lon: float | None = None


@dataclass(frozen=True)
class PirepAssessment:
    views: list[PirepView]
    hits: dict[str, list[RuleHit]]  # segment_id -> PIREP_MOD_PLUS hits (yellow)
    facts: list[Fact]  # one per applied PIREP, validated fields only
    # ids of RELEVANT reports (fresh, near a segment) whose reader/provider failed: the caller
    # must treat this as a feed failure (red NO_DATA), a fresh report may have been missed
    reader_errors: list[str] = field(default_factory=list)


# ---------------------------------------------------------------- helpers
def make_reader(
    provider: LLMProvider, *, cache: ResponseCache | None = None, model: str | None = None
) -> Reader:
    """A ``reader`` for :func:`assess_pireps` bound to a provider and response cache."""
    return partial(read_pirep, provider=provider, cache=cache, model=model)


def pirep_fact_id(pirep_id: str) -> str:
    return fact_ids.pirep(_SAFE_ID.sub("", pirep_id)[:40] or "UNKNOWN")


def pirep_inputs_from_records(records: Sequence[Any]) -> list[PirepInput]:
    """``ingest`` PIREP RawRecords (GeoJSON features) -> :class:`PirepInput`. Records that
    cannot be read are skipped (the feed's own ok/failed status covers outages)."""
    out: list[PirepInput] = []
    for r in records:
        try:
            feat = json.loads(r.payload)
            props = feat.get("properties") or {}
            raw = props.get("rawOb")
            if not isinstance(raw, str):
                continue
            lat = lon = None
            coords = (feat.get("geometry") or {}).get("coordinates")
            if isinstance(coords, list) and len(coords) >= 2:
                lon, lat = float(coords[0]), float(coords[1])
            ref = str(r.ref)
            out.append(
                PirepInput(
                    id=ref.split(":", 1)[-1],
                    raw_text=raw,
                    observed_at=r.observed_at,
                    raw_ref=ref,
                    lat=lat,
                    lon=lon,
                )
            )
        except (ValueError, TypeError, AttributeError):
            continue
    return out


def load_ident_coords(data_dir: Path) -> dict[str, tuple[float, float]]:
    """Corridor idents (and their K-prefixed station ids) -> (lat, lon), for reports whose
    only location is an ident and that have no feed geometry."""
    doc = json.loads((data_dir / "corridor" / "waypoints.json").read_text())
    out: dict[str, tuple[float, float]] = {}
    for w in doc["waypoints"]:
        pt = (float(w["lat"]), float(w["lon"]))
        out[w["ident"]] = pt
        out[f"K{w['ident']}"] = pt
    return out


def _valid_point(lat: float | None, lon: float | None) -> tuple[float, float] | None:
    if lat is None or lon is None:
        return None
    if not (math.isfinite(lat) and math.isfinite(lon)) or not in_pirep_area(lat, lon):
        return None
    return lat, lon


def _distances(pt: tuple[float, float], segments: Mapping[str, Line]) -> dict[str, float]:
    return {sid: geo.point_to_polyline_mi(pt[0], pt[1], line) for sid, line in segments.items()}


def _mi(d: float) -> int:
    return int(round(d))


def _alt_text(alt: int | None) -> str:
    return f"at {alt:,} ft" if alt is not None else "at an unreported altitude"


def _hazard_phrase(ext: PirepExtraction) -> str:
    hz = _HAZARD_TEXT[ext.hazard]
    return hz if ext.severity == "unknown" else f"{ext.severity} {hz}"


def _counts(ext: PirepExtraction) -> bool:
    if ext.hazard not in APPLY_HAZARDS:
        return False
    return ext.hazard in ANY_SEVERITY_HAZARDS or ext.severity in MOD_PLUS


def build_pirep_fact(
    p: PirepInput,
    ext: PirepExtraction,
    distances: Mapping[str, float],
    valid_at: datetime,
    *,
    point: tuple[float, float] | None = None,
    ident_coords: Mapping[str, tuple[float, float]] | None = None,
) -> Fact:
    """The PIREP fact, from validated fields only (never ``p.raw_text``).

    The extraction's ident is quoted only when it is a corridor ident or in
    ``ident_coords`` (a known place); otherwise the position is described in code as the
    distance from the nearest corridor waypoint."""
    when = hhmmz(p.observed_at)
    age = max(0, int((valid_at - p.observed_at).total_seconds() // 60))
    coords = ident_coords or {}
    ident = ext.location_ident
    trusted = ident is not None and (ident in KNOWN_IDENTS or ident in coords)
    where = f" near {ident}" if trusted else ""
    extra: dict[str, float | str] = {}
    if not trusted and point is not None:
        wps = {k: v for k, v in coords.items() if len(k) == 3}
        if wps:
            wp, d = min(
                ((k, geo.haversine_mi(point[0], point[1], v[0], v[1])) for k, v in wps.items()),
                key=lambda kv: (kv[1], kv[0]),
            )
            where = f", {_mi(d)} mi from {wp}"
            extra[f"distance_from_{wp}_mi"] = _mi(d)
    segs = sorted(distances)
    near = ", ".join(f"{_mi(distances[s])} mi from {s}" for s in segs)
    values: dict[str, float | str] = {
        "hazard": ext.hazard,
        "severity": ext.severity,
        "observed_z": when,
        "age_min": age,
    }
    if ext.altitude_ft is not None:
        values["altitude_ft"] = ext.altitude_ft
    if trusted and ident:
        values["location"] = ident
    values.update(extra)
    for s in segs:
        values[f"distance_{s.replace('-', '_')}_mi"] = _mi(distances[s])
    return Fact(
        id=pirep_fact_id(p.id),
        kind="pirep",
        text=(
            f"Pilot report at {when} ({age} min old): {_hazard_phrase(ext)} "
            f"{_alt_text(ext.altitude_ft)}{where}; {near}"
        ),
        values=values,
        source=f"PIREP {when} (fields validated by the SkyCheck PIREP reader)",
        observed_at=p.observed_at,
        raw_ref=p.raw_ref,
        sim=False,
    )


def _hit(p: PirepInput, ext: PirepExtraction, segment_id: str, dist: float) -> RuleHit:
    return RuleHit(
        rule_id=RULE_ID,
        color="yellow",
        message=(
            f"{_hazard_phrase(ext)} reported {_alt_text(ext.altitude_ft)}, "
            f"{_mi(dist)} mi from {segment_id} (PIREP {hhmmz(p.observed_at)})"
        ),
        observed=f"{ext.severity} {ext.hazard}",
        threshold="moderate",
        threshold_source=PIREP_RADIUS.source,
        fact_ids=[pirep_fact_id(p.id)],
    )


def _view(
    p: PirepInput,
    status: str,
    reason: str,
    ext: PirepExtraction | None = None,
    segment_ids: Sequence[str] = (),
) -> PirepView:
    return PirepView(
        id=p.id,
        raw_ref=p.raw_ref,
        observed_at=p.observed_at,
        extraction=ext,
        status=status,
        reason=reason,
        segment_ids=list(segment_ids),
    )


def _flagged(signals: Sequence[str]) -> str:
    return "injection suspected (code heuristic: " + ", ".join(signals) + "); never applied"


# ---------------------------------------------------------------- assessment
def _assess_one(
    p: PirepInput,
    segments: Mapping[str, Line],
    valid_at: datetime,
    reader: Reader,
    ident_coords: Mapping[str, tuple[float, float]],
) -> tuple[PirepView, dict[str, float], tuple[float, float] | None]:
    """(view, {segment_id: distance}, point) -- distances only when the report applies."""
    heur = injection_heuristic(p.raw_text)
    age = valid_at - p.observed_at
    pre: str | None = None
    if age < -timedelta(seconds=FUTURE_AGE_TOLERANCE_S):
        pre = "reported after the valid time"
    elif age > timedelta(minutes=PIREP_MAX_AGE.value):
        pre = f"older than {int(PIREP_MAX_AGE.value)} min"
    feed_pt = _valid_point(p.lat, p.lon)
    radius = float(PIREP_RADIUS.value)
    if pre is None and feed_pt is not None and segments:
        nearest = min(_distances(feed_pt, segments).values())
        if nearest > radius:
            pre = f"{_mi(nearest)} mi from the nearest segment (limit {int(radius)} mi)"
    if pre is not None:  # not relevant: no model call; still flagged if it looks injected
        if heur:
            return _view(p, "flagged", f"{_flagged(heur)}; also {pre}"), {}, None
        return _view(p, "ignored", pre), {}, None

    try:
        rr = reader(p.raw_text)
    except Exception as e:  # noqa: BLE001 - a reader crash drops the report, never applies it
        rr = ReaderResult(None, "dropped", f"reader error ({type(e).__name__})", tuple(heur))
    model_flag = rr.extraction is not None and rr.extraction.injection_suspected
    if heur or rr.status == "flagged" or model_flag:  # defence in depth: any flag
        if rr.status == "flagged":
            reason = rr.reason
        elif heur:
            reason = _flagged(heur)
        else:
            reason = "injection suspected (reader model flagged it); never applied"
        ext = rr.extraction
        if ext is not None:
            # model-written free text of a suspected injection is never stored or shown
            ext = ext.model_copy(update={"injection_suspected": True, "location_ident": None})
        return _view(p, "flagged", reason, ext), {}, None
    if rr.status != "ok" or rr.extraction is None:
        return _view(p, "dropped", rr.reason), {}, None
    ext = rr.extraction

    pt = feed_pt or _valid_point(ext.lat, ext.lon)
    if pt is None and ext.location_ident:
        pt = ident_coords.get(ext.location_ident)
    if pt is None:
        return _view(p, "ignored", "location unknown (no position in the area)", ext), {}, None
    if not _counts(ext):
        what = "no hazard" if ext.hazard == "none" else f"{ext.severity} {ext.hazard}"
        return _view(p, "ignored", f"{what}: below the moderate-or-worse rule", ext), {}, None
    if ext.altitude_ft is not None and ext.altitude_ft > PIREP_MAX_ALT.value:
        return (
            _view(
                p,
                "ignored",
                f"reported at {ext.altitude_ft:,} ft, above {int(PIREP_MAX_ALT.value):,} ft",
                ext,
            ),
            {},
            None,
        )
    dists = _distances(pt, segments)
    near = {s: d for s, d in dists.items() if d <= radius}
    if not near:
        nearest = min(dists.values()) if dists else math.inf
        txt = f"{_mi(nearest)} mi" if math.isfinite(nearest) else "far"
        return (
            _view(p, "ignored", f"{txt} from the nearest segment (limit {int(radius)} mi)", ext),
            {},
            None,
        )
    segs = sorted(near)
    reason = f"{_hazard_phrase(ext)} {_alt_text(ext.altitude_ft)} within {int(radius)} mi"
    return _view(p, "applied", reason + f" of {', '.join(segs)}", ext, segs), near, pt


def _is_reader_error(reason: str) -> bool:
    return reason.startswith(_READER_ERROR_PREFIXES)


def _dropped_relevant(
    p: PirepInput,
    view: PirepView,
    segments: Mapping[str, Line],
    valid_at: datetime,
    hits: dict[str, list[RuleHit]],
    facts: list[Fact],
    reader_errors: list[str],
) -> None:
    """A dropped report is relevant: _assess_one only reads reports that are fresh and (when
    the feed gave a position) within PIREP_RADIUS. A reader/provider ERROR means a fresh report
    may have been missed: the caller fails the feed (red NO_DATA). Output that arrived but
    failed validation raises the nearby segments to yellow PIREP_UNREADABLE. Without a feed
    position every segment counts as near. Facts use code-only fields (time, distance)."""
    if _is_reader_error(view.reason):
        reader_errors.append(p.id)
        return
    pt = _valid_point(p.lat, p.lon)
    radius = float(PIREP_RADIUS.value)
    dists = _distances(pt, segments) if pt is not None else {}
    near = (
        {s: d for s, d in dists.items() if d <= radius}
        if pt is not None
        else dict.fromkeys(segments)
    )
    if not near:
        return
    when = hhmmz(p.observed_at)
    age = max(0, int((valid_at - p.observed_at).total_seconds() // 60))
    fid = pirep_fact_id(p.id)
    values: dict[str, float | str] = {"status": "unreadable", "observed_z": when, "age_min": age}
    parts = []
    for sid in sorted(near):
        d = near[sid]
        if d is not None:
            values[f"distance_{sid.replace('-', '_')}_mi"] = _mi(d)
            parts.append(f"{_mi(d)} mi from {sid}")
        else:
            parts.append(sid)
    facts.append(
        Fact(
            id=fid,
            kind="pirep",
            text=(
                f"Pilot report at {when} ({age} min old) could not be read (reader output "
                f"invalid); treated as a possible hazard: {', '.join(parts)}"
            ),
            values=values,
            source=f"PIREP {when} (reader output invalid)",
            observed_at=p.observed_at,
            raw_ref=p.raw_ref,
            sim=False,
        )
    )
    for sid in sorted(near):
        d = near[sid]
        where = f"{_mi(d)} mi from {sid}" if d is not None else f"near {sid}"
        hits.setdefault(sid, []).append(
            RuleHit(
                rule_id=UNREADABLE_RULE_ID,
                color="yellow",
                message=f"unreadable pilot report {where} (PIREP {when}): possible hazard",
                observed="unreadable",
                threshold="readable",
                threshold_source=PIREP_RADIUS.source,
                fact_ids=[fid],
            )
        )


def assess_pireps_with_facts(
    pireps: Sequence[PirepInput],
    segments: Mapping[str, Line],
    valid_at: datetime,
    *,
    reader: Reader,
    ident_coords: Mapping[str, tuple[float, float]] | None = None,
) -> PirepAssessment:
    """Views for every PIREP, PIREP_MOD_PLUS hits per segment, and the facts they cite.

    ``segments``: segment id -> line in (lon, lat) order (``cycle.load_segment_lines``).
    ``valid_at``: the time the statuses describe (ages are measured from it). ``reader``:
    ``make_reader(provider, cache=...)``. Never raises for a single bad report.
    """
    coords = dict(ident_coords or {})
    views: list[PirepView] = []
    hits: dict[str, list[RuleHit]] = {}
    facts: list[Fact] = []
    reader_errors: list[str] = []
    seen: set[str] = set()
    for p in pireps:
        if p.id in seen:
            continue
        seen.add(p.id)
        try:
            view, near, pt = _assess_one(p, segments, valid_at, reader, coords)
        except Exception as e:  # noqa: BLE001 - one bad report never breaks the others
            log.warning("pireps.assess_error id=%s type=%s", p.id, type(e).__name__)
            view = _view(p, "dropped", f"assessment error ({type(e).__name__})")
            near, pt = {}, None
        views.append(view)
        if view.status == "dropped":
            _dropped_relevant(p, view, segments, valid_at, hits, facts, reader_errors)
        if view.status == "applied" and view.extraction is not None and near:
            facts.append(
                build_pirep_fact(p, view.extraction, near, valid_at, point=pt, ident_coords=coords)
            )
            for sid in sorted(near):
                hits.setdefault(sid, []).append(_hit(p, view.extraction, sid, near[sid]))
    log.info(
        "pireps.assessed n=%d applied=%d flagged=%d dropped=%d",
        len(views),
        sum(v.status == "applied" for v in views),
        sum(v.status == "flagged" for v in views),
        sum(v.status == "dropped" for v in views),
    )
    return PirepAssessment(views, hits, facts, reader_errors)


def assess_pireps(
    pireps: Sequence[PirepInput],
    segments: Mapping[str, Line],
    valid_at: datetime,
    *,
    reader: Reader,
    ident_coords: Mapping[str, tuple[float, float]] | None = None,
) -> tuple[list[PirepView], dict[str, list[RuleHit]]]:
    """:func:`assess_pireps_with_facts` without the facts."""
    a = assess_pireps_with_facts(
        pireps, segments, valid_at, reader=reader, ident_coords=ident_coords
    )
    return a.views, a.hits
