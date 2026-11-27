"""Basic id-tagged facts for a cycle (M2). The LLM lane's `llm/facts.py` replaces/extends this.

`build_facts` is pure. It makes:
- one `metar` fact per station observation that has a time (id `fact_ids.metar`),
- one `cwa` / `gairmet` fact per `HazardArea` (id `fact_ids.hazard(feed, area.id)`),
- one `freshness` fact per NO_DATA subject: every missing/unusable station, every failed feed,
  and every `F-FRESH-...` id a rule hit already points to (so a hit can never dangle).

Every fact states `sim=False` (these are real observations; SIM facts come with the flights).
`raw_ref` points into `CycleResult.raw`, which keeps the original record (the UI evidence).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime

from skycheck.contracts import Fact, HazardArea, RawRecordOut, SegmentStatus, StationObs
from skycheck.core import fact_ids
from skycheck.core.rules import prediction_pct
from skycheck.ingest.source import RawRecord

_FRESH_ID = re.compile(r"^F-FRESH-(?P<subject>[A-Z0-9_-]+)-\d{12}$")
_PRED_ID = re.compile(r"^F-PRED-[A-Z0-9_-]+-\d{12}$")


def _hhmm(t: datetime) -> str:
    return f"{t.astimezone(UTC):%H:%M}Z"


def _num(x: float) -> str:
    return f"{x:g}"


def metar_fact(obs: StationObs) -> Fact | None:
    if obs.missing or obs.observed_at is None:
        return None
    t = obs.observed_at
    parts = [
        f"visibility {_num(obs.visibility_mi)} mi"
        if obs.visibility_mi is not None
        else "visibility not reported"
    ]
    if obs.ceiling_ft is not None:
        parts.append(f"ceiling {obs.ceiling_ft} ft")
    elif obs.sky_reported:
        parts.append("no ceiling")
    else:
        parts.append("sky condition not reported")
    parts.extend(obs.present_weather)
    values: dict[str, float | str] = {}
    if obs.visibility_mi is not None:
        values["visibility_mi"] = obs.visibility_mi
    if obs.ceiling_ft is not None:
        values["ceiling_ft"] = obs.ceiling_ft
    return Fact(
        id=fact_ids.metar(obs.icao, t),
        kind="metar",
        text=f"{obs.icao} {', '.join(parts)} at {_hhmm(t)}",
        values=values,
        source=f"METAR {obs.icao} {t.astimezone(UTC):%d%H%M}Z",
        observed_at=t,
        raw_ref=obs.raw_ref,
        sim=False,
    )


def hazard_fact(area: HazardArea, valid_at: datetime) -> Fact:
    label = "CWA" if area.feed == "cwa" else "G-AIRMET"
    window = ""
    if area.valid_from and area.valid_to:
        window = f", valid {_hhmm(area.valid_from)} to {_hhmm(area.valid_to)}"
    return Fact(
        id=fact_ids.hazard(area.feed, area.id),
        kind=area.feed,
        text=f"{label} {area.hazard} area near the corridor{window}",
        values={"hazard": area.hazard},
        source=label,
        observed_at=area.valid_from or valid_at,
        raw_ref=area.raw_ref,
        sim=False,
    )


def freshness_fact(
    fact_id: str,
    subject: str,
    valid_at: datetime,
    obs: StationObs | None,
    feed_error: str | None,
) -> Fact:
    values: dict[str, float | str] = {}
    if obs is not None:
        if obs.missing or obs.observed_at is None:
            text = f"{subject} has no usable METAR at {_hhmm(valid_at)}"
        else:
            age_min = round((valid_at - obs.observed_at).total_seconds() / 60)
            values["age_min"] = age_min
            text = f"{subject} METAR is {age_min} min old at {_hhmm(valid_at)}"
            if obs.visibility_mi is None:
                text += ", visibility not reported"
            if obs.ceiling_ft is None and not obs.sky_reported:
                text += ", sky condition not reported"
    else:
        text = f"{subject} data unavailable at {_hhmm(valid_at)}"
        if feed_error:
            text += f" ({feed_error})"
    return Fact(
        id=fact_id,
        kind="freshness",
        text=text,
        values=values,
        source="SkyCheck freshness check",
        observed_at=valid_at,
        raw_ref=None,
        sim=False,
    )


def prediction_fact(fact_id: str, st: SegmentStatus) -> Fact:
    """What the forecast model said (or that there is none yet) for one segment."""
    values: dict[str, float | str] = {}
    if st.p_below_limits is None:
        text = f"no forecast available for {st.segment_id}"
    else:
        pct = prediction_pct(st.p_below_limits)
        values["p_below_limits"] = st.p_below_limits
        values["probability_pct"] = pct
        text = f"forecast chance of below-limits weather on {st.segment_id}: {_num(pct)}%"
    return Fact(
        id=fact_id,
        kind="prediction",
        text=text,
        values=values,
        source="SkyCheck weather model" if values else "SkyCheck (no model loaded)",
        observed_at=st.valid_at,
        raw_ref=None,
        sim=False,
    )


def freshness_subjects(
    valid_at: datetime,
    stations: Iterable[StationObs],
    statuses: Iterable[SegmentStatus],
    failed_feeds: Iterable[str],
) -> dict[str, str]:
    """fact id -> subject (a station ICAO or a feed name) for everything NO_DATA can cite."""
    out: dict[str, str] = {}
    for obs in stations:
        if obs.missing:
            out[fact_ids.freshness(obs.icao, valid_at)] = obs.icao
    for feed in failed_feeds:
        out[fact_ids.freshness(feed, valid_at)] = feed.upper()
    for st in statuses:
        for icao in st.missing_stations:
            out[fact_ids.freshness(icao, st.valid_at)] = icao
        for hit in st.hits:
            for fid in hit.fact_ids:
                m = _FRESH_ID.match(fid)
                if m:
                    out[fid] = m["subject"]
    return out


def build_facts(
    valid_at: datetime,
    stations: list[StationObs],
    hazards: list[HazardArea],
    statuses: list[SegmentStatus],
    failed_feeds: Mapping[str, str],
    records: Mapping[str, RawRecord],
) -> tuple[list[Fact], list[RawRecordOut]]:
    """(facts, raw): `raw` holds the original record for every fact that has a raw_ref.

    `failed_feeds` maps feed name -> error text. Facts are de-duplicated by id and sorted by id
    so a replayed cycle yields an identical list (the briefing cache key depends on it).
    """
    by_icao = {s.icao: s for s in stations}
    facts: dict[str, Fact] = {}
    for obs in stations:
        f = metar_fact(obs)
        if f is not None:
            facts[f.id] = f
    for area in hazards:
        f = hazard_fact(area, valid_at)
        facts[f.id] = f
    for fid, subject in freshness_subjects(valid_at, stations, statuses, failed_feeds).items():
        if fid not in facts:
            facts[fid] = freshness_fact(
                fid,
                subject,
                valid_at,
                by_icao.get(subject),
                failed_feeds.get(subject.lower()),
            )
    for st in statuses:
        for hit in st.hits:
            for fid in hit.fact_ids:
                if _PRED_ID.match(fid) and fid not in facts:
                    facts[fid] = prediction_fact(fid, st)
    raw: dict[str, RawRecordOut] = {}
    for f in facts.values():
        rec = records.get(f.raw_ref) if f.raw_ref else None
        if rec is not None and rec.ref not in raw:
            raw[rec.ref] = RawRecordOut(
                ref=rec.ref, feed=rec.feed, observed_at=rec.observed_at, payload=rec.payload
            )
    return [facts[k] for k in sorted(facts)], [raw[k] for k in sorted(raw)]


def dangling_fact_ids(
    statuses: Iterable[SegmentStatus], facts: Iterable[Fact]
) -> dict[str, set[str]]:
    """segment_id -> ids its hits cite that are not in `facts` (must be empty)."""
    known = {f.id for f in facts}
    bad: dict[str, set[str]] = {}
    for st in statuses:
        missing = {fid for h in st.hits for fid in h.fact_ids} - known
        if missing:
            bad[st.segment_id] = missing
    return bad
