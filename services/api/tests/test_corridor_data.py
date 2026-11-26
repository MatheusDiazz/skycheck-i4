"""Consistency of the committed corridor files (data/corridor/)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from skycheck.config import REPO_ROOT

CORRIDOR = REPO_ROOT / "data" / "corridor"
EXPECTED_SEGMENTS = {"LAL-TPA", "LAL-STX", "ISM-STX", "ISM-MCO", "MCO-MLB", "MCO-TIX"}
EXPECTED_ROUTES = {"ORL-TPA", "ORL-SPC", "ORL-STX", "TPA-STX"}
# AGENTS.md §4 route table
EXPECTED_ROUTE_SEGMENTS = {
    "ORL-TPA": ["ISM-MCO", "ISM-STX", "LAL-STX", "LAL-TPA"],
    "ORL-SPC": ["MCO-MLB"],
    "ORL-STX": ["ISM-MCO", "ISM-STX"],
    "TPA-STX": ["LAL-TPA", "LAL-STX"],
}


def load(name: str) -> Any:
    return json.loads((Path(CORRIDOR) / name).read_text())


def test_waypoints() -> None:
    wps = {w["ident"]: w for w in load("waypoints.json")["waypoints"]}
    assert set(wps) == {"TPA", "LAL", "STX", "ISM", "MCO", "ORL", "MLB", "TIX", "GIF", "BOW"}
    assert wps["STX"]["approx"] is True
    assert all(not w["approx"] for i, w in wps.items() if i != "STX")
    assert wps["TPA"]["lat"] == 27.97547 and wps["TPA"]["lon"] == -82.53325


def test_segment_ids_are_undirected_and_alphabetical() -> None:
    feats = load("segments.geojson")["features"]
    ids = {f["properties"]["id"] for f in feats}
    assert ids == EXPECTED_SEGMENTS
    wps = {w["ident"]: w for w in load("waypoints.json")["waypoints"]}
    for f in feats:
        a, b = f["properties"]["id"].split("-")
        assert a < b, f"{a}-{b} not alphabetical"
        assert f["geometry"]["type"] == "LineString"
        # geometry runs a -> b
        assert f["geometry"]["coordinates"] == [
            [wps[a]["lon"], wps[a]["lat"]],
            [wps[b]["lon"], wps[b]["lat"]],
        ]


def test_every_route_segment_exists_and_matches_agents_table() -> None:
    segs = {f["properties"]["id"] for f in load("segments.geojson")["features"]}
    routes = {f["properties"]["id"]: f["properties"] for f in load("routes.geojson")["features"]}
    assert set(routes) == EXPECTED_ROUTES
    for rid, props in routes.items():
        ids = [s["id"] for s in props["segments"]]
        assert set(ids) <= segs, rid
        assert sorted(ids) == sorted(EXPECTED_ROUTE_SEGMENTS[rid]), rid
        assert all(isinstance(s["forward"], bool) for s in props["segments"])
        for alt in props["alternates"]:
            assert {s["id"] for s in alt["segments"]} <= segs
    assert [a["destination"] for a in routes["ORL-SPC"]["alternates"]] == ["TIX"]


def test_route_directions_are_consistent_with_flight_order() -> None:
    """Walking the segments in order with their `forward` flags must be connected."""
    for f in load("routes.geojson")["features"]:
        p = f["properties"]
        pos = p["waypoints"][1] if p["waypoints"][0] == "ORL" else p["waypoints"][0]
        for s in p["segments"]:
            a, b = s["id"].split("-")
            start, end = (a, b) if s["forward"] else (b, a)
            assert start == pos, (p["id"], s)
            pos = end
        assert pos == p["waypoints"][-1]


def test_every_segment_has_stations_and_borrowing_is_flagged() -> None:
    segs = {f["properties"]["id"] for f in load("segments.geojson")["features"]}
    stations = load("stations.json")["segments"]
    assert set(stations) == segs
    for sid, s in stations.items():
        assert s["stations"], sid
        assert all(len(i) == 4 and i.startswith("K") for i in s["stations"])
        touches_stx = "STX" in sid.split("-")
        assert s["borrowed"] is touches_stx, sid
        if touches_stx:
            assert {"KLAL", "KGIF", "KBOW"} <= set(s["stations"])
            assert set(s["borrowed_stations"]) == {"KLAL", "KGIF", "KBOW"}
        else:
            assert s["borrowed_stations"] == []


def test_entry_exit_one_per_vertiport() -> None:
    wps = {w["ident"]: w for w in load("waypoints.json")["waypoints"]}
    vertiports = {i for i, w in wps.items() if w["vertiport"]}
    ee = load("entry_exit.geojson")["features"]
    assert {f["properties"]["ident"] for f in ee} == vertiports
    assert len(ee) == len(vertiports)
    assert all(f["geometry"]["type"] == "Point" for f in ee)
    assert {"TPA", "ORL", "STX"} <= vertiports


def test_ingest_station_list_matches_stations_json() -> None:
    from skycheck.ingest.aviationweather import STATIONS

    in_json = {s for v in load("stations.json")["segments"].values() for s in v["stations"]}
    assert in_json <= set(STATIONS)
