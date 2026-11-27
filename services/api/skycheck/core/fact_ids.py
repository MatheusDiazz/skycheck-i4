"""Stable fact ids shared by rules (RuleHit.fact_ids), the fact builder and the checker.

Pure functions; the same input always gives the same id, so replayed days and the briefing
cache (keyed by the fact list) are deterministic.
"""

from __future__ import annotations

from datetime import UTC, datetime


def _stamp(t: datetime) -> str:
    return t.astimezone(UTC).strftime("%Y%m%d%H%M")


def metar(icao: str, observed_at: datetime) -> str:
    return f"F-METAR-{icao}-{_stamp(observed_at)}"


def taf(icao: str, issued_at: datetime) -> str:
    return f"F-TAF-{icao}-{_stamp(issued_at)}"


def hazard(feed: str, hazard_id: str) -> str:
    return f"F-{feed.upper()}-{hazard_id}"


def pirep(pirep_id: str) -> str:
    return f"F-PIREP-{pirep_id}"


def freshness(subject: str, valid_at: datetime) -> str:
    """NO_DATA evidence: subject is a station ICAO or a feed name."""
    return f"F-FRESH-{subject.upper()}-{_stamp(valid_at)}"


def prediction(segment_id: str, valid_at: datetime) -> str:
    return f"F-PRED-{segment_id}-{_stamp(valid_at)}"


def timing(flight_id: str, segment_id: str) -> str:
    return f"F-TIME-{flight_id}-{segment_id}"


def alternative(flight_id: str, departure_at: datetime, destination: str, segment_id: str) -> str:
    """One segment of one suggested alternative (its own timing; not the original flight's)."""
    return f"F-ALT-{flight_id}-{_stamp(departure_at)}-{destination}-{segment_id}"


def rule(segment_id: str, rule_id: str, valid_at: datetime, subject: str | None = None) -> str:
    """One rule hit on one segment. ``subject`` tells apart hits with the same rule id on the
    same segment (VIS_LT_3 at KLAL and at KGIF; NO_DATA for KLAL, KGIF, KBOW; two CWAs): the
    station, feed or hazard id the hit is about, or a hit index when it has none."""
    if subject:
        return f"F-RULE-{segment_id}-{rule_id}-{subject.upper()}-{_stamp(valid_at)}"
    return f"F-RULE-{segment_id}-{rule_id}-{_stamp(valid_at)}"


def traffic(icao24: str, observed_at: datetime, flight_id: str | None = None) -> str:
    """A traffic fact; with `flight_id` it is the conflict between that aircraft and flight."""
    base = f"F-TRAFFIC-{icao24}-{_stamp(observed_at)}"
    return f"{base}-{flight_id}" if flight_id else base
