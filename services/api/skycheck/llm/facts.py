"""Build the id-tagged ``Fact`` list: the ONLY input the briefing LLM ever sees.

Pure functions: no clock, no network, no LLM. The same ``CycleResult`` (plus flight) always
gives the same facts in the same order, so the briefing cache key (SHA-256 of prompt version
+ fact list) is stable across replays.

Every ``Fact.text`` is code-generated here (or comes from the cycle, which also generates it
in code). Every number a sentence may quote sits in ``Fact.values`` under a key that names its
unit (``visibility_mi``, ``ceiling_ft``, ``age_min``, ``probability_pct``, ``distance_mi``,
``alt_ft``, ``minutes``); ``llm/checker.py`` relies on those suffixes for unit matching.
Times are ``"HH:MMZ"`` strings.

Safety notes:

* A segment the caller asks about that has no ``SegmentStatus`` gets a red ``NO_DATA``
  status fact (contracts: "a segment absent here is red").
* Station freshness facts carry ``status`` = ``fresh`` | ``stale`` | ``missing`` |
  ``incomplete``; only *fresh* stations also get a METAR value fact, so the model is never
  handed weather numbers from stale data (safety rule 2).
* Raw PIREP text never appears here; PIREP facts come from the cycle, built from validated
  fields only (safety rule 5).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime

from skycheck.contracts import (
    Color,
    CycleResult,
    Fact,
    Flight,
    HazardArea,
    RuleHit,
    SegmentStatus,
    StationObs,
)
from skycheck.core import fact_ids, freshness, rules, thresholds

NO_DATA_RULE = "NO_DATA"
# Freshness statuses that mean NO_DATA (the checker requires "data missing" wording).
NO_DATA_STATUSES: frozenset[str] = frozenset({"stale", "missing", "incomplete"})

# rule_id -> unit-keyed value name used for RuleHit.observed / RuleHit.threshold.
_RULE_VALUE_KEY: dict[str, str] = {
    "VIS_LT_3": "visibility_mi",
    "VIS_3_5": "visibility_mi",
    "CEIL_LT_1000": "ceiling_ft",
    "CEIL_1000_3000": "ceiling_ft",
    "TS_WITHIN_20": "distance_mi",
    "P_BELOW_GT_30": "probability_pct",
    "P_BELOW_GT_60": "probability_pct",
    "TRAFFIC_NEAR": "distance_mi",
    "TRAFFIC_IN_ZONE": "distance_mi",
    "NO_DATA": "age_min",
}


# ---------------------------------------------------------------- small helpers
def hhmmz(t: datetime) -> str:
    """UTC ``"HH:MMZ"`` (the only time format facts use)."""
    return t.astimezone(UTC).strftime("%H:%MZ")


def _stamp(t: datetime) -> str:
    return t.astimezone(UTC).strftime("%Y%m%d%H%M")


def segment_status_id(segment_id: str, valid_at: datetime) -> str:
    """Id of the code-decided color fact for one segment at one time."""
    return f"F-SEG-{segment_id}-{_stamp(valid_at)}"


def flight_status_id(flight_id: str, valid_at: datetime) -> str:
    return f"F-FLIGHT-{flight_id}-{_stamp(valid_at)}"


def _num(v: float) -> float | int:
    """Ints stay ints so fact text and values print the same way ("3", not "3.0")."""
    f = float(v)
    return int(f) if f.is_integer() else round(f, 2)


def _rule_value(rule_id: str, v: float | str) -> tuple[str, float | str]:
    """Unit-keyed (suffix, value) for an observed/threshold value of a hit."""
    if isinstance(v, str):
        return "", v
    key = _RULE_VALUE_KEY.get(rule_id, "value")
    if key == "probability_pct" and 0 <= v <= 1:
        return key, _num(round(v * 100))
    return key, _num(v)


def _age_min(obs: StationObs, valid_at: datetime) -> int | None:
    """Observation age at ``valid_at`` (replay time). Falls back to ``age_s``."""
    if obs.observed_at is not None:
        return round((valid_at - obs.observed_at).total_seconds() / 60)
    if obs.age_s is not None:
        return round(obs.age_s / 60)
    return None


def station_freshness_status(obs: StationObs | None, valid_at: datetime) -> str:
    """``fresh`` | ``stale`` | ``missing`` | ``incomplete``, as decided by ``core.freshness``.

    Only a label for the fact: the usable / not usable decision is
    :func:`skycheck.core.freshness.check_station` (90.4 min old is stale, not "90 min").
    """
    if obs is None or obs.missing or obs.observed_at is None:
        return "missing"
    if freshness.check_station(obs, valid_at).ok:
        return "fresh"
    return "incomplete" if freshness.is_recent(obs, valid_at) else "stale"


def is_no_data_fact(f: Fact) -> bool:
    """True when a fact is evidence of missing or stale data (NO_DATA)."""
    if f.values.get("rule_id") == NO_DATA_RULE:
        return True
    if f"-{NO_DATA_RULE}-" in f.id and f.id.startswith("F-RULE-"):
        return True
    return f.kind == "freshness" and str(f.values.get("status", "")) in NO_DATA_STATUSES


# ---------------------------------------------------------------- fact builders
_STAMP_TAIL = re.compile(r"-\d{12}$")
_KIND_HEAD = re.compile(r"^(?:METAR|FRESH|TAF)-")
# Numbers with a unit inside a code-generated hit message ("22 mi from the segment").
_MSG_QTY = re.compile(
    r"(?<![\w.,])(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)\s*(mi|ft|%|min|kt|mph|nm)"
    r"(?![A-Za-z])"
)
_MSG_UNIT_KEY = {"%": "pct"}


def _hit_subject(hit: RuleHit) -> str | None:
    """The station / feed / hazard a hit is about, from the first fact it references."""
    if not hit.fact_ids:
        return None
    s = hit.fact_ids[0]
    s = s[2:] if s.startswith("F-") else s
    return _KIND_HEAD.sub("", _STAMP_TAIL.sub("", s)) or None


def rule_fact_ids(status: SegmentStatus) -> list[str]:
    """One distinct rule-fact id per hit, in hit order.

    A rule id that occurs once on the segment keeps the short id; repeated rule ids (VIS_LT_3
    at KLAL and at KGIF, NO_DATA for several stations, several TS areas) get the hit's
    subject, and the hit index if subjects still collide. Never two hits on one id.
    """
    counts: dict[str, int] = {}
    for h in status.hits:
        counts[h.rule_id] = counts.get(h.rule_id, 0) + 1
    out: list[str] = []
    for i, h in enumerate(status.hits, start=1):
        if counts[h.rule_id] == 1:
            fid = fact_ids.rule(status.segment_id, h.rule_id, status.valid_at)
        else:
            subject = _hit_subject(h) or f"H{i}"
            fid = fact_ids.rule(status.segment_id, h.rule_id, status.valid_at, subject)
            if fid in out:
                fid = fact_ids.rule(status.segment_id, h.rule_id, status.valid_at, f"{subject}-{i}")
        out.append(fid)
    return out


def _message_values(message: str, values: dict[str, float | str]) -> None:
    """Make every number+unit of the code-generated message quotable (rule 4): the message
    is part of the fact text, so its rounded numbers ("22 mi") must be in ``values``."""
    have = {(str(k).rsplit("_", 1)[-1], v) for k, v in values.items()}
    n = 0
    for m in _MSG_QTY.finditer(message):
        raw, unit = m.group(1).replace(",", ""), m.group(2)
        num = float(raw)
        v: float | int = int(num) if num.is_integer() and "." not in raw else num
        key_unit = _MSG_UNIT_KEY.get(unit, unit)
        if (key_unit, v) in have or (key_unit, float(v)) in have:
            continue
        n += 1
        values[f"message_{n}_{key_unit}"] = v
        have.add((key_unit, v))


def _rule_fact(status: SegmentStatus, hit: RuleHit, fact_id: str | None = None) -> Fact:
    values: dict[str, float | str] = {
        "segment_id": status.segment_id,
        "rule_id": hit.rule_id,
        "color": hit.color,
        "threshold_source": hit.threshold_source,
    }
    if hit.observed is not None:
        key, v = _rule_value(hit.rule_id, hit.observed)
        values[f"observed_{key}" if key else "observed"] = v
    if hit.threshold is not None:
        key, v = _rule_value(hit.rule_id, hit.threshold)
        values[f"threshold_{key}" if key else "threshold"] = v
    subject = _hit_subject(hit)
    if subject:
        values["subject"] = subject
    _message_values(hit.message, values)
    return Fact(
        id=fact_id or fact_ids.rule(status.segment_id, hit.rule_id, status.valid_at),
        kind="rule",
        text=f"{status.segment_id} rule {hit.rule_id} ({hit.color}): {hit.message}",
        values=values,
        source=f"SkyCheck rules ({hit.threshold_source})",
        observed_at=status.valid_at,
        sim=False,
    )


def _segment_fact(status: SegmentStatus) -> Fact:
    rules = ", ".join(h.rule_id for h in status.hits) or "no rule hits"
    text = (
        f"{status.segment_id} is {status.color.upper()} at {hhmmz(status.valid_at)} "
        f"(code-decided; weather {status.weather_color}, traffic {status.traffic_color}; "
        f"{rules})"
    )
    values: dict[str, float | str] = {
        "segment_id": status.segment_id,
        "color": status.color,
        "weather_color": status.weather_color,
        "traffic_color": status.traffic_color,
        "valid_at_z": hhmmz(status.valid_at),
    }
    if status.borrowed_station:
        text += f"; borrows stations {', '.join(status.stations)}"
        values["borrowed_stations"] = " ".join(status.stations)
    if status.missing_stations:
        values["missing_stations"] = " ".join(status.missing_stations)
    return Fact(
        id=segment_status_id(status.segment_id, status.valid_at),
        kind="rule",
        text=text,
        values=values,
        source="SkyCheck rules",
        observed_at=status.valid_at,
        sim=False,
    )


def _absent_segment_facts(segment_id: str, valid_at: datetime) -> list[Fact]:
    """A requested segment with no status is red NO_DATA (never silently dropped)."""
    seg = Fact(
        id=segment_status_id(segment_id, valid_at),
        kind="rule",
        text=f"{segment_id} is RED at {hhmmz(valid_at)} (code-decided; no status computed: "
        "NO_DATA)",
        values={"segment_id": segment_id, "color": "red", "valid_at_z": hhmmz(valid_at)},
        source="SkyCheck rules",
        observed_at=valid_at,
        sim=False,
    )
    rule = Fact(
        id=fact_ids.rule(segment_id, NO_DATA_RULE, valid_at),
        kind="rule",
        text=f"{segment_id} rule NO_DATA (red): no status was computed for this segment",
        values={"segment_id": segment_id, "rule_id": NO_DATA_RULE, "color": "red"},
        source="SkyCheck rules",
        observed_at=valid_at,
        sim=False,
    )
    return [seg, rule]


def _prediction_fact(status: SegmentStatus) -> Fact | None:
    if status.p_below_limits is None:
        return None  # the NO_PREDICTION hit already has a rule fact
    pct = round(status.p_below_limits * 100)
    return Fact(
        id=fact_ids.prediction(status.segment_id, status.valid_at),
        kind="prediction",
        text=f"{status.segment_id}: model probability of below-limits conditions {pct}% "
        f"at {hhmmz(status.valid_at)}",
        values={
            "segment_id": status.segment_id,
            "probability_pct": pct,
            "valid_at_z": hhmmz(status.valid_at),
        },
        source="SkyCheck weather model",
        observed_at=status.valid_at,
        sim=False,
    )


def _freshness_fact(
    icao: str, obs: StationObs | None, valid_at: datetime, *, no_data: bool = False
) -> Fact:
    status = station_freshness_status(obs, valid_at)
    if no_data and status == "fresh":  # core said NO_DATA (e.g. metar feed failed)
        status = "missing"
    max_age = _num(thresholds.METAR_MAX_AGE.value)
    values: dict[str, float | str] = {
        "station": icao,
        "status": status,
        "max_age_min": max_age,
    }
    age = _age_min(obs, valid_at) if obs is not None else None
    if status == "missing" or age is None:
        text = f"{icao}: no usable METAR (data missing)"
    else:
        values["age_min"] = age
        text = f"{icao} METAR is {age} min old (limit {max_age} min)"
        if obs is not None and obs.observed_at is not None:
            values["observed_at_z"] = hhmmz(obs.observed_at)
            text += f", observed {hhmmz(obs.observed_at)}"
        if status == "stale":
            text += "; stale"
        elif status == "incomplete":
            text += "; visibility or sky condition missing"
    return Fact(
        id=fact_ids.freshness(icao, valid_at),
        kind="freshness",
        text=text,
        values=values,
        source=f"SkyCheck freshness ({thresholds.METAR_MAX_AGE.source})",
        observed_at=valid_at,
        raw_ref=obs.raw_ref if obs is not None else None,
        sim=False,
    )


def _metar_fact(obs: StationObs) -> Fact | None:
    if obs.observed_at is None or obs.visibility_mi is None:
        return None
    vis = _num(obs.visibility_mi)
    values: dict[str, float | str] = {
        "station": obs.icao,
        "visibility_mi": vis,
        "observed_at_z": hhmmz(obs.observed_at),
    }
    parts = [f"{obs.icao} visibility {vis} mi"]
    if obs.ceiling_ft is not None:
        values["ceiling_ft"] = obs.ceiling_ft
        parts.append(f"ceiling {obs.ceiling_ft} ft")
    else:
        parts.append("no ceiling")
    if obs.present_weather:
        values["present_weather"] = " ".join(obs.present_weather)
        parts.append(f"weather {' '.join(obs.present_weather)}")
    return Fact(
        id=fact_ids.metar(obs.icao, obs.observed_at),
        kind="metar",
        text=f"{', '.join(parts)} at {hhmmz(obs.observed_at)}",
        values=values,
        source=f"METAR {obs.icao} {obs.observed_at.astimezone(UTC).strftime('%d%H%MZ')}",
        observed_at=obs.observed_at,
        raw_ref=obs.raw_ref,
        sim=False,
    )


def _hazard_fact(h: HazardArea, observed_at: datetime) -> Fact:
    values: dict[str, float | str] = {"hazard_id": h.id, "hazard": h.hazard, "feed": h.feed}
    text = f"{h.feed.upper()} {h.id}: {h.hazard} area"
    if h.valid_from is not None:
        values["valid_from_z"] = hhmmz(h.valid_from)
        text += f" from {hhmmz(h.valid_from)}"
    if h.valid_to is not None:
        values["valid_to_z"] = hhmmz(h.valid_to)
        text += f" until {hhmmz(h.valid_to)}"
    return Fact(
        id=fact_ids.hazard(h.feed, h.id),
        kind=h.feed,
        text=text,
        values=values,
        source=f"{h.feed.upper()} {h.id}",
        observed_at=h.valid_from or observed_at,
        raw_ref=h.raw_ref,
        sim=False,
    )


# ---------------------------------------------------------------- assembly
def _with_status(cyc: Fact, ours: dict[str, float | str]) -> Fact:
    """A cycle freshness fact without ``status`` gets ours (and the station), never others."""
    if cyc.kind != "freshness" or "status" in cyc.values or "status" not in ours:
        return cyc
    extra = {k: ours[k] for k in ("status", "station") if k in ours and k not in cyc.values}
    return cyc.model_copy(update={"values": {**cyc.values, **extra}})


class _Collector:
    """Ordered, de-duplicated facts. Facts the cycle already has win over synthesized ones."""

    def __init__(self, result: CycleResult) -> None:
        self._cycle = {f.id: f for f in result.facts}
        self._hazards = {fact_ids.hazard(h.feed, h.id): h for h in result.hazards}
        self._valid_at = result.valid_at
        self._out: dict[str, Fact] = {}

    def add(self, fact: Fact | None) -> None:
        if fact is None or fact.id in self._out:
            return
        cyc = self._cycle.get(fact.id)
        self._out[fact.id] = fact if cyc is None else _with_status(cyc, fact.values)

    def add_ref(self, fid: str) -> None:
        """A fact id a RuleHit points to: take the cycle's fact, or rebuild a hazard.

        A freshness fact referenced by a hit is NO_DATA evidence: without a status of its
        own it is labelled ``missing`` (the checker then requires "data missing" wording).
        """
        if fid in self._out:
            return
        if fid in self._cycle:
            ours: dict[str, float | str] = {"status": "missing"}
            subject = _KIND_HEAD.sub("", _STAMP_TAIL.sub("", fid.removeprefix("F-")))
            if re.fullmatch(r"K[A-Z]{3}", subject):
                ours["station"] = subject
            self._out[fid] = _with_status(self._cycle[fid], ours)
        elif fid in self._hazards:
            self._out[fid] = _hazard_fact(self._hazards[fid], self._valid_at)

    def get(self, fid: str) -> Fact | None:
        return self._out.get(fid)

    def facts(self) -> list[Fact]:
        return list(self._out.values())


def _add_statuses(
    c: _Collector,
    result: CycleResult,
    segment_ids: Iterable[str],
    statuses: Sequence[SegmentStatus],
) -> None:
    by_seg: dict[str, SegmentStatus] = {}
    for s in statuses:
        by_seg.setdefault(s.segment_id, s)
    obs_by_icao = {o.icao: o for o in result.stations}
    stations_seen: list[str] = []
    for seg in segment_ids:
        status = by_seg.get(seg)
        if status is None:
            for f in _absent_segment_facts(seg, result.valid_at):
                c.add(f)
            info = next((i for i in result.segments if i.segment_id == seg), None)
            stations_seen.extend(info.stations if info else [])
            continue
        c.add(_segment_fact(status))
        for hit, rid in zip(status.hits, rule_fact_ids(status), strict=True):
            c.add(_rule_fact(status, hit, rid))
            for fid in hit.fact_ids:
                c.add_ref(fid)
        c.add(_prediction_fact(status))
        stations_seen.extend(status.stations)
    core_missing = {m for s in statuses for m in s.missing_stations}
    for icao in dict.fromkeys(stations_seen):  # ordered unique
        obs = obs_by_icao.get(icao)
        fresh = _freshness_fact(icao, obs, result.valid_at, no_data=icao in core_missing)
        c.add(fresh)
        shown = c.get(fresh.id) or fresh
        if obs is not None and fresh.values.get("status") == shown.values.get("status") == "fresh":
            c.add(_metar_fact(obs))


def facts_for_segments(result: CycleResult, segment_ids: Sequence[str]) -> list[Fact]:
    """Facts for these segments at the cycle's ``valid_at``: status, hits, evidence, stations.

    Order: per segment (in the given order) the status fact, a rule fact per hit followed by
    the cycle facts that hit references, the prediction; then one freshness fact (and, when
    fresh, one METAR fact) per assigned station. De-duplicated by id, first wins.
    """
    c = _Collector(result)
    _add_statuses(c, result, list(dict.fromkeys(segment_ids)), result.statuses)
    return c.facts()


def flight_color(flight: Flight, statuses_at_eta: Sequence[SegmentStatus]) -> Color:
    """The color the flight facts state: ``core.rules.combine`` of the flight's stored
    status and its code-decided segment colors at ETA. Nothing is decided here: a segment
    without a status is the NO_DATA red the absent-segment facts also state (rule 2).

    Only ever more cautious than ``flight.status`` (safety rule 3).
    """
    seen = {s.segment_id: s.color for s in statuses_at_eta}
    no_data: Color = "red"
    return rules.combine(flight.status, *(seen.get(t.segment_id, no_data) for t in flight.timings))


def facts_for_flight(
    result: CycleResult, flight: Flight, statuses_at_eta: Sequence[SegmentStatus]
) -> list[Fact]:
    """Flight status + timing facts, then :func:`facts_for_segments`-style facts per segment
    using the statuses *at this flight's ETAs*."""
    c = _Collector(result)
    color = flight_color(flight, statuses_at_eta)
    c.add(
        Fact(
            id=flight_status_id(flight.id, result.valid_at),
            kind="rule",
            text=f"{flight.id} ({flight.route_id}, SIM) is {color.upper()} (code-decided, "
            f"worst segment at its ETAs); departs {hhmmz(flight.departure_at)}, cruise "
            f"{flight.cruise_alt_ft} ft at {_num(flight.cruise_mph)} mph",
            values={
                "flight_id": flight.id,
                "route_id": flight.route_id,
                "color": color,
                "departure_z": hhmmz(flight.departure_at),
                "cruise_alt_ft": flight.cruise_alt_ft,
                "cruise_mph": _num(flight.cruise_mph),
            },
            source="SkyCheck rules + SIM schedule",
            observed_at=result.valid_at,
            sim=True,
        )
    )
    for t in flight.timings:
        enter_min = round((t.enter_at - flight.departure_at).total_seconds() / 60)
        exit_min = round((t.exit_at - flight.departure_at).total_seconds() / 60)
        c.add(
            Fact(
                id=fact_ids.timing(flight.id, t.segment_id),
                kind="timing",
                text=f"{flight.id} enters {t.segment_id} at {hhmmz(t.enter_at)} "
                f"({enter_min} min after departure) and exits at {hhmmz(t.exit_at)} "
                f"({exit_min} min after departure)",
                values={
                    "segment_id": t.segment_id,
                    "enter_at_z": hhmmz(t.enter_at),
                    "exit_at_z": hhmmz(t.exit_at),
                    "minutes_from_departure": enter_min,
                    "exit_minutes_from_departure": exit_min,
                },
                source="SkyCheck timing (SIM flight)",
                observed_at=result.valid_at,
                sim=True,
            )
        )
    segs = [t.segment_id for t in flight.timings]
    _add_statuses(c, result, list(dict.fromkeys(segs)), statuses_at_eta)
    return c.facts()


def fact_list_text(facts: Sequence[Fact]) -> list[str]:
    """The plain fallback list the UI shows when a briefing fails the checker."""
    out = []
    for f in facts:
        line = f"[{f.id}] {f.text} (source: {f.source}"
        line += ", SIM)" if f.sim else ")"
        out.append(line)
    return out
