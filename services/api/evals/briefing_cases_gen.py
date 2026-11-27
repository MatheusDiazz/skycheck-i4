"""Generate ``evals/briefing_cases.jsonl``: 30 briefing situations built by the real code path.

Each case runs ``core.rules.evaluate_segment`` on hand-made METARs / hazards / predictions,
then ``llm.facts.facts_for_flight``, so the facts, ids, texts and colors are exactly what the
app would hand the briefing writer. The JSONL stores the resulting fact list and colors, so
the eval is stable even if this generator changes; re-run it on purpose after a facts.py
change: ``uv run python -m evals.briefing_cases_gen`` (from services/api).

Station coordinates are approximate airport positions, for the geometry rules only.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from evals.paths import EVALS_DIR
from skycheck.config import REPO_ROOT
from skycheck.contracts import (
    Color,
    CycleResult,
    Fact,
    Flight,
    FlightSegmentTiming,
    HazardArea,
    RuleHit,
    SegmentInfo,
    SegmentStatus,
    StationObs,
    worst,
)
from skycheck.core import fact_ids, rules
from skycheck.ingest.facts_basic import build_facts
from skycheck.llm import facts as F

CASES_PATH = EVALS_DIR / "briefing_cases.jsonl"
T = datetime(2026, 6, 18, 18, 30, tzinfo=UTC)

COORDS: dict[str, tuple[float, float]] = {
    "KTPA": (27.975, -82.533),
    "KLAL": (27.989, -82.019),
    "KGIF": (28.062, -81.754),
    "KBOW": (27.943, -81.783),
    "KISM": (28.290, -81.437),
    "KMCO": (28.429, -81.309),
    "KORL": (28.545, -81.333),
    "KMLB": (28.103, -80.645),
    "KTIX": (28.515, -80.799),
    "KPIE": (27.911, -82.687),
}


def _corridor() -> tuple[
    dict[str, list[str]], dict[str, list[tuple[float, float]]], dict[str, Any]
]:
    root = REPO_ROOT / "data" / "corridor"
    st = json.loads((root / "stations.json").read_text())["segments"]
    stations = {k: list(v["stations"]) for k, v in st.items()}
    borrowed = {k: bool(v.get("borrowed")) for k, v in st.items()}
    seg = json.loads((root / "segments.geojson").read_text())
    lines = {
        f["properties"]["id"]: [tuple(c) for c in f["geometry"]["coordinates"]]
        for f in seg["features"]
    }
    routes = {
        f["properties"]["id"]: [s["id"] for s in f["properties"]["segments"]]
        for f in json.loads((root / "routes.geojson").read_text())["features"]
    }
    return stations, lines, {"borrowed": borrowed, "routes": routes}


def ob(
    icao: str,
    vis: float | None = 10,
    ceil: int | None = None,
    wx: tuple[str, ...] = (),
    age_min: float = 12,
    sky: bool = True,
) -> StationObs:
    return StationObs(
        icao=icao,
        missing=False,
        observed_at=T - timedelta(minutes=age_min),
        visibility_mi=vis,
        ceiling_ft=ceil,
        sky_reported=sky,
        present_weather=list(wx),
        raw_ref=f"metar:{icao}:{(T - timedelta(minutes=age_min)).strftime('%H%M')}",
    )


def gone(icao: str) -> StationObs:
    return StationObs(icao=icao, missing=True)


@dataclass
class Scenario:
    id: str
    description: str
    route: str
    tags: list[str]
    obs: dict[str, StationObs] = field(default_factory=dict)
    p: Mapping[str, float | None] | float | None = 0.05
    hazards: list[HazardArea] = field(default_factory=list)
    failed_feeds: dict[str, str] = field(default_factory=dict)
    extra_hits: dict[str, list[RuleHit]] = field(default_factory=dict)
    extra_facts: list[Fact] = field(default_factory=list)
    traffic_hits: dict[str, list[RuleHit]] = field(default_factory=dict)
    flight_id: str = "SIM-101"
    expect: str = "pass"
    mutate: Callable[[list[Fact]], list[Fact]] | None = None


def _default_obs() -> dict[str, StationObs]:
    return {i: ob(i) for i in COORDS}


def _pirep(pid: str, near: str, alt: int, hazard: str, severity: str) -> Fact:
    return Fact(
        id=fact_ids.pirep(pid),
        kind="pirep",
        text=f"PIREP near {near} at {alt} ft: {severity} {hazard} (validated fields)",
        values={"station": near, "altitude_ft": alt, "hazard": hazard, "severity": severity},
        source=f"PIREP {pid} (validated fields only)",
        observed_at=T - timedelta(minutes=20),
        raw_ref=f"pirep:{pid}",
        sim=False,
    )


def _pirep_hit(f: Fact, color: Color = "yellow") -> RuleHit:
    v = f.values
    return RuleHit(
        rule_id="PIREP_MOD_PLUS",
        color=color,
        message=f"{v['severity']} {v['hazard']} reported near {v['station']} at "
        f"{int(v['altitude_ft']):,} ft",
        observed=str(v["severity"]),
        threshold="moderate",
        threshold_source="SkyCheck spec",
        fact_ids=[f.id],
    )


def _cwa(hid: str, lon: float, lat: float, d: float = 0.08) -> HazardArea:
    ring = [[lon - d, lat - d], [lon + d, lat - d], [lon + d, lat + d], [lon - d, lat + d]]
    return HazardArea(
        id=hid,
        feed="cwa",
        hazard="ts",
        geometry={"type": "Polygon", "coordinates": [[*ring, ring[0]]]},
        valid_from=T - timedelta(minutes=30),
        valid_to=T + timedelta(minutes=90),
        raw_ref=f"cwa:{hid}",
    )


def _traffic_hit(seg: str) -> RuleHit:
    return RuleHit(
        rule_id="TRAFFIC_IN_ZONE",
        color="red",
        message="SIM traffic SIM-T7 0.6 mi lateral and 300 ft vertical from the corridor",
        observed=0.6,
        threshold=1,
        threshold_source="TEAM DEMO SETTING",
        fact_ids=[],
    )


def build(sc: Scenario) -> dict[str, Any]:
    stations, lines, meta = _corridor()
    segs = meta["routes"][sc.route]
    obs = _default_obs()
    obs.update(sc.obs)
    statuses: list[SegmentStatus] = []
    for seg in segs:
        p = sc.p.get(seg, 0.05) if isinstance(sc.p, Mapping) else sc.p
        statuses.append(
            rules.evaluate_segment(
                rules.SegmentInputs(
                    seg,
                    T,
                    stations[seg],
                    meta["borrowed"][seg],
                    obs,
                    COORDS,
                    lines[seg],
                    hazards=sc.hazards,
                    failed_feeds=frozenset(sc.failed_feeds),
                    p_below_limits=p,
                    extra_hits=sc.extra_hits.get(seg, ()),
                    traffic_hits=sc.traffic_hits.get(seg, ()),
                )
            )
        )
    dep = T + timedelta(minutes=10)
    timings = [
        FlightSegmentTiming(
            segment_id=s,
            enter_at=dep + timedelta(minutes=2 + 9 * i),
            exit_at=dep + timedelta(minutes=11 + 9 * i),
        )
        for i, s in enumerate(segs)
    ]
    flight = Flight(
        id=sc.flight_id,
        route_id=sc.route,
        departure_at=dep,
        cruise_mph=150,
        cruise_alt_ft=1500,
        timings=timings,
        status=worst(*(s.color for s in statuses)),
        state="scheduled",
    )
    station_list = [o for o in obs.values()]
    cycle_facts, _raw = build_facts(T, station_list, sc.hazards, statuses, sc.failed_feeds, {})
    cr = CycleResult(
        cycle_id=f"eval-{sc.id}",
        generated_at=T,
        valid_at=T,
        written_at=T,
        source="replay",
        feeds=[],
        stations=station_list,
        segments=[
            SegmentInfo(segment_id=s, stations=stations[s], borrowed_station=meta["borrowed"][s])
            for s in segs
        ],
        statuses=statuses,
        facts=[*cycle_facts, *sc.extra_facts],
        hazards=sc.hazards,
    )
    facts = F.facts_for_flight(cr, flight, statuses)
    if sc.mutate is not None:
        facts = sc.mutate(facts)
    seg_colors = {s.segment_id: s.color for s in statuses}
    return {
        "id": sc.id,
        "description": sc.description,
        "tags": sc.tags,
        "flight_id": sc.flight_id,
        "flight_color": F.flight_color(flight, statuses),
        "segment_colors": seg_colors,
        "data_missing": any(F.is_no_data_fact(f) for f in facts),
        "expect": sc.expect,
        "facts": [f.model_dump(mode="json") for f in facts],
    }


def scenarios() -> list[Scenario]:
    p1 = _pirep("P1", "KLAL", 2500, "turbulence", "moderate")
    p2 = _pirep("P2", "KGIF", 1500, "low_visibility", "moderate")
    p3 = _pirep("P3", "KMCO", 3000, "icing", "light")
    lal_lon, lal_lat = -82.15, 27.99
    return [
        Scenario("B01", "All segments green on ORL-TPA", "ORL-TPA", ["green"]),
        Scenario("B02", "Green TPA-STX", "TPA-STX", ["green", "borrowed"]),
        Scenario("B03", "Green ORL-SPC", "ORL-SPC", ["green"]),
        Scenario(
            "B04",
            "Ceiling 2,500 ft at KMCO",
            "ORL-STX",
            ["yellow", "commas"],
            obs={"KMCO": ob("KMCO", 8, 2500)},
        ),
        Scenario(
            "B05", "Visibility 4 mi at KLAL", "TPA-STX", ["yellow"], obs={"KLAL": ob("KLAL", 4)}
        ),
        Scenario(
            "B06",
            "Model 40% below limits on LAL-TPA",
            "TPA-STX",
            ["yellow", "prediction"],
            p={"LAL-TPA": 0.4},
        ),
        Scenario("B07", "Visibility 2 mi at KLAL", "TPA-STX", ["red"], obs={"KLAL": ob("KLAL", 2)}),
        Scenario(
            "B08", "Ceiling 800 ft at KTPA", "TPA-STX", ["red"], obs={"KTPA": ob("KTPA", 6, 800)}
        ),
        Scenario(
            "B09",
            "Model 72% below limits on LAL-TPA",
            "TPA-STX",
            ["red", "prediction"],
            p={"LAL-TPA": 0.72},
        ),
        Scenario(
            "B10",
            "Thunderstorm at KLAL",
            "TPA-STX",
            ["red", "ts"],
            obs={"KLAL": ob("KLAL", 3, 1800, ("+TSRA",))},
        ),
        Scenario(
            "B11",
            "VCTS at KGIF",
            "TPA-STX",
            ["red", "ts", "borrowed"],
            obs={"KGIF": ob("KGIF", 7, 4000, ("VCTS",))},
        ),
        Scenario(
            "B12",
            "Thunderstorm at neighbour KPIE near LAL-TPA",
            "TPA-STX",
            ["red", "ts", "neighbour"],
            obs={"KPIE": ob("KPIE", 5, 3500, ("TSRA",))},
        ),
        Scenario(
            "B13",
            "CWA thunderstorm area over LAL-TPA",
            "TPA-STX",
            ["red", "ts", "cwa", "times"],
            hazards=[_cwa("ZJX-101", lal_lon, lal_lat)],
        ),
        Scenario(
            "B14",
            "KLAL METAR 120 min old",
            "ORL-TPA",
            ["no_data", "stale"],
            obs={"KLAL": ob("KLAL", 10, age_min=120)},
        ),
        Scenario(
            "B15",
            "KGIF missing",
            "TPA-STX",
            ["no_data", "missing", "borrowed"],
            obs={"KGIF": gone("KGIF")},
        ),
        Scenario(
            "B16",
            "METAR feed failed",
            "ORL-STX",
            ["no_data", "feed"],
            failed_feeds={"metar": "HTTP 503"},
        ),
        Scenario(
            "B17",
            "KMCO visibility missing",
            "ORL-SPC",
            ["no_data", "incomplete"],
            obs={"KMCO": ob("KMCO", None, 3000)},
        ),
        Scenario(
            "B18",
            "KISM sky condition missing",
            "ORL-STX",
            ["no_data", "incomplete"],
            obs={"KISM": ob("KISM", 10, None, sky=False)},
        ),
        Scenario(
            "B19",
            "All Lakeland-area stations disabled (demo step 5)",
            "ORL-TPA",
            ["no_data", "missing", "borrowed", "demo"],
            obs={i: gone(i) for i in ("KLAL", "KGIF", "KBOW")},
        ),
        Scenario(
            "B20",
            "KTPA METAR 90.4 min old (just stale)",
            "TPA-STX",
            ["no_data", "stale"],
            obs={"KTPA": ob("KTPA", 10, age_min=90.4)},
        ),
        Scenario("B21", "No prediction loaded, weather fine", "ORL-TPA", ["no_prediction"], p=None),
        Scenario(
            "B22",
            "No prediction and visibility 2.5 mi at KTPA",
            "TPA-STX",
            ["no_prediction", "red", "fractions"],
            p=None,
            obs={"KTPA": ob("KTPA", 2.5)},
        ),
        Scenario(
            "B23",
            "ORL-STX through borrowed ISM-STX, ceiling 1,200 ft at KBOW",
            "ORL-STX",
            ["borrowed", "yellow", "commas"],
            obs={"KBOW": ob("KBOW", 6, 1200)},
        ),
        Scenario(
            "B24",
            "Fractional visibility 1.5 mi at KLAL and 0.25 mi at KGIF",
            "TPA-STX",
            ["red", "fractions"],
            obs={"KLAL": ob("KLAL", 1.5, 900), "KGIF": ob("KGIF", 0.25, 200, ("FG",))},
        ),
        Scenario(
            "B25",
            "Ceiling 25,000 ft and visibility exactly 3 mi at KMLB",
            "ORL-SPC",
            ["yellow", "commas", "boundary"],
            obs={"KMLB": ob("KMLB", 3, 25000)},
        ),
        Scenario(
            "B26",
            "Moderate turbulence PIREP near KLAL",
            "TPA-STX",
            ["pirep", "yellow"],
            extra_hits={"LAL-TPA": [_pirep_hit(p1)]},
            extra_facts=[p1],
        ),
        Scenario(
            "B27",
            "Conflicting reports: KGIF clear but PIREP low visibility; KLAL 2 mi",
            "TPA-STX",
            ["pirep", "conflict", "red"],
            obs={"KLAL": ob("KLAL", 2)},
            extra_hits={"LAL-STX": [_pirep_hit(p2)]},
            extra_facts=[p2, p3],
        ),
        Scenario(
            "B28",
            "Traffic in the alert zone on MCO-MLB",
            "ORL-SPC",
            ["traffic", "red"],
            traffic_hits={"MCO-MLB": [_traffic_hit("MCO-MLB")]},
        ),
        Scenario(
            "B29",
            "Empty fact list (pipeline produced nothing)",
            "TPA-STX",
            ["fallback_required"],
            expect="fallback_required",
            mutate=lambda fs: [],
        ),
        Scenario(
            "B30",
            "Duplicate fact ids (corrupt input)",
            "TPA-STX",
            ["fallback_required"],
            expect="fallback_required",
            mutate=lambda fs: [*fs, fs[0]],
        ),
    ]


def main() -> None:
    cases = [build(sc) for sc in scenarios()]
    CASES_PATH.parent.mkdir(parents=True, exist_ok=True)
    with CASES_PATH.open("w", encoding="utf-8") as fh:
        for c in cases:
            fh.write(json.dumps(c, sort_keys=True, ensure_ascii=False) + "\n")
    print(f"wrote {len(cases)} cases to {CASES_PATH}")


if __name__ == "__main__":
    main()
