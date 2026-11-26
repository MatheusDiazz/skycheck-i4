"""Generate data/corridor/{waypoints.json,segments,routes,entry_exit}.geojson + stations.json.

Deterministic: re-running rewrites identical files. The committed outputs are the
source of truth; edit the tables below and re-run to change the corridor
(AGENTS.md §4 table; record changes in an ADR).

File shapes (for other lanes):
- waypoints.json: {"waypoints": [{ident,name,lat,lon,approx,vertiport,stations}]}
- segments.geojson: LineString features, properties {id, a, b}; id = "<a>-<b>" with a < b
  alphabetically; geometry runs a -> b.
- routes.geojson: LineString features, properties {id, origin, destination, direction,
  waypoints, segments: [{id, forward}], alternates: [...]}. `forward` is true when the
  flight travels the segment a -> b, false when it travels b -> a. The geometry starts at
  the origin waypoint (ORL is reached from MCO through a short access leg, not a segment).
- entry_exit.geojson: Point per vertiport, properties {ident, kind, toward, approx, role}.
- stations.json: {"segments": {id: {stations, borrowed, borrowed_stations}}}
"""

from __future__ import annotations

import json
from pathlib import Path

OUT = Path(__file__).resolve().parents[1] / "data" / "corridor"

# ident: (name, lat, lon, approx, vertiport) - docs/data-sources.md "Waypoint coordinates"
WAYPOINTS: dict[str, tuple[str, float, float, bool, bool]] = {
    "TPA": ("Tampa Intl", 27.97547, -82.53325, False, True),
    "LAL": ("Lakeland Linder Intl", 27.98764, -82.01900, False, False),
    "GIF": ("Winter Haven Rgnl", 28.06292, -81.75331, False, False),
    "BOW": ("Bartow Exec", 27.94336, -81.78344, False, False),
    "STX": ("SunTrax, Polk Pkwy (SR 570), Auburndale", 28.1193, -81.8303, True, True),
    "ISM": ("Kissimmee Gateway", 28.28981, -81.43708, False, False),
    "MCO": ("Orlando Intl", 28.42939, -81.30899, False, False),
    "ORL": ("Orlando Exec", 28.54546, -81.33293, False, True),
    "MLB": ("Melbourne Orlando Intl", 28.10275, -80.64525, False, True),
    "TIX": ("Space Coast Rgnl", 28.51480, -80.79923, False, True),
}

WAYPOINT_STATIONS: dict[str, list[str]] = {
    "TPA": ["KTPA"],
    "LAL": ["KLAL"],
    "GIF": ["KGIF"],
    "BOW": ["KBOW"],
    "STX": ["KLAL", "KGIF", "KBOW"],  # borrowed
    "ISM": ["KISM"],
    "MCO": ["KMCO", "KORL"],
    "ORL": ["KORL"],
    "MLB": ["KMLB"],
    "TIX": ["KTIX"],
}

SEGMENTS = ["LAL-TPA", "LAL-STX", "ISM-STX", "ISM-MCO", "MCO-MLB", "MCO-TIX"]

# route id -> waypoints in flight order
ROUTES: dict[str, list[str]] = {
    "ORL-TPA": ["ORL", "MCO", "ISM", "STX", "LAL", "TPA"],
    "ORL-SPC": ["ORL", "MCO", "MLB"],
    "ORL-STX": ["ORL", "MCO", "ISM", "STX"],
    "TPA-STX": ["TPA", "LAL", "STX"],
}
ALTERNATES: dict[str, list[list[str]]] = {"ORL-SPC": [["ORL", "MCO", "TIX"]]}

BORROWED_STATIONS = ["KLAL", "KGIF", "KBOW"]
STX_SEGMENTS = {"LAL-STX", "ISM-STX"}
# Stations on each segment: both end waypoints' stations, plus the borrowed trio for STX.
SEGMENT_STATIONS: dict[str, list[str]] = {
    "LAL-TPA": ["KLAL", "KTPA"],
    "LAL-STX": ["KLAL", "KGIF", "KBOW"],
    "ISM-STX": ["KISM", "KLAL", "KGIF", "KBOW"],
    "ISM-MCO": ["KISM", "KMCO", "KORL"],
    "MCO-MLB": ["KMCO", "KORL", "KMLB"],
    "MCO-TIX": ["KMCO", "KORL", "KTIX"],
}

ENTRY_FRACTION = 0.05  # entry/exit point sits 5% of the first leg out from the vertiport


def lonlat(ident: str) -> list[float]:
    _, lat, lon, _, _ = WAYPOINTS[ident]
    return [lon, lat]


def seg_id(a: str, b: str) -> str:
    x, y = sorted((a, b))
    return f"{x}-{y}"


def feature(geom_type: str, coords: object, props: dict[str, object]) -> dict[str, object]:
    return {
        "type": "Feature",
        "properties": props,
        "geometry": {"type": geom_type, "coordinates": coords},
    }


def path_segments(path: list[str]) -> list[dict[str, object]]:
    out: list[dict[str, object]] = []
    for a, b in zip(path, path[1:], strict=False):
        sid = seg_id(a, b)
        if sid not in SEGMENTS:
            continue  # access leg such as ORL -> MCO
        out.append({"id": sid, "forward": a < b})
    return out


def dump(name: str, data: object) -> None:
    (OUT / name).write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    dump(
        "waypoints.json",
        {
            "source": "FAA US_Airport (WGS84); STX = OSM SunTrax polygon centre, approximate",
            "waypoints": [
                {
                    "ident": i,
                    "name": n,
                    "lat": lat,
                    "lon": lon,
                    "approx": approx,
                    "vertiport": vp,
                    "stations": WAYPOINT_STATIONS[i],
                }
                for i, (n, lat, lon, approx, vp) in WAYPOINTS.items()
            ],
        },
    )
    seg_feats = []
    for sid in SEGMENTS:
        a, b = sid.split("-")
        assert a < b, sid
        seg_feats.append(feature("LineString", [lonlat(a), lonlat(b)], {"id": sid, "a": a, "b": b}))
    dump("segments.geojson", {"type": "FeatureCollection", "features": seg_feats})

    route_feats = []
    for rid, path in ROUTES.items():
        origin, dest = rid.split("-")
        props: dict[str, object] = {
            "id": rid,
            "origin": path[0],
            "destination": dest,
            "direction": f"{origin}->{dest}",
            "waypoints": path,
            "segments": path_segments(path),
            "alternates": [
                {"destination": alt[-1], "waypoints": alt, "segments": path_segments(alt)}
                for alt in ALTERNATES.get(rid, [])
            ],
        }
        route_feats.append(feature("LineString", [lonlat(w) for w in path], props))
    dump("routes.geojson", {"type": "FeatureCollection", "features": route_feats})

    # Entry/exit: one per vertiport, nudged toward the neighbouring waypoint on its first route.
    first_leg: dict[str, str] = {}
    for path in [*ROUTES.values(), *(p for alts in ALTERNATES.values() for p in alts)]:
        first_leg.setdefault(path[0], path[1])
        first_leg.setdefault(path[-1], path[-2])
    ee = []
    for ident, (_, _, _, approx, vp) in WAYPOINTS.items():
        if not vp:
            continue
        nxt = first_leg[ident]
        (x0, y0), (x1, y1) = lonlat(ident), lonlat(nxt)
        pt = [round(x0 + (x1 - x0) * ENTRY_FRACTION, 6), round(y0 + (y1 - y0) * ENTRY_FRACTION, 6)]
        ee.append(
            feature(
                "Point",
                pt,
                {
                    "ident": ident,
                    "kind": "entry_exit",
                    "toward": nxt,
                    "approx": approx,
                    "role": "vertiport corridor entry/exit",
                },
            )
        )
    dump("entry_exit.geojson", {"type": "FeatureCollection", "features": ee})

    dump(
        "stations.json",
        {
            "segments": {
                sid: {
                    "stations": SEGMENT_STATIONS[sid],
                    "borrowed": sid in STX_SEGMENTS,
                    "borrowed_stations": BORROWED_STATIONS if sid in STX_SEGMENTS else [],
                }
                for sid in SEGMENTS
            }
        },
    )


if __name__ == "__main__":
    main()
