"""Download FAA ADDS airspace ONCE, clip to the I-4 corridor, write data/corridor/.

AGENTS.md §11: FAA ADDS is never called live (org-wide ArcGIS quota, 429 above it).
Run this by hand when the 28-day AIRAC data changes, then commit the outputs.

    cd services/api && uv run python ../scripts/fetch_airspace.py [--cache-dir DIR]

Outputs (data/corridor/):
  airspace.geojson  Class_Airspace (B/C/D/E) clipped to the bbox
  troutes.geojson   ATS_Route with TYPE_CODE='RNAV' and LEVEL_='L' (T-routes) clipped to the bbox

Needs shapely (dev dependency).
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from pathlib import Path
from typing import Any

import httpx
from shapely import set_precision
from shapely.geometry import box, mapping, shape

LOG = logging.getLogger("fetch_airspace")

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "data" / "corridor"
USER_AGENT = "SkyCheck-I4-prototype"
# lat/lon bbox from docs/data-sources.md: south, west, north, east
SOUTH, WEST, NORTH, EAST = 27.5, -82.8, 28.9, -80.4
URL = "https://adds-faa.opendata.arcgis.com/api/download/v1/items/{item}/geojson?layers=0"
CLASS_AIRSPACE = "c6a62360338e408cb1512366ad61559e"
ATS_ROUTE = "acf64966af5f48a1a40fdbcb31238ba7"
MAX_ATTEMPTS = 5


def download(item: str, dest: Path) -> None:
    """Stream the GeoJSON to `dest`, backing off on 429/5xx (honours Retry-After)."""
    url = URL.format(item=item)
    delay = 30.0
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            with (
                httpx.Client(
                    headers={"User-Agent": USER_AGENT}, follow_redirects=True, timeout=300
                ) as client,
                client.stream("GET", url) as r,
            ):
                if r.status_code == 429 or r.status_code >= 500:
                    wait = float(r.headers.get("Retry-After", delay))
                    LOG.warning(
                        "HTTP %s from ADDS (attempt %d); sleeping %.0fs",
                        r.status_code,
                        attempt,
                        wait,
                    )
                    time.sleep(wait)
                    delay *= 2
                    continue
                r.raise_for_status()
                tmp = dest.with_suffix(".part")
                with tmp.open("wb") as fh:
                    for chunk in r.iter_bytes():
                        fh.write(chunk)
                tmp.replace(dest)
                LOG.info("downloaded %s (%.1f MB)", item, dest.stat().st_size / 1e6)
                return
        except httpx.TransportError as exc:
            LOG.warning("transport error %s (attempt %d); sleeping %.0fs", exc, attempt, delay)
            time.sleep(delay)
            delay *= 2
    raise SystemExit(f"giving up on {item} after {MAX_ATTEMPTS} attempts")


def clip(features: list[dict[str, Any]], keep: Any = None) -> list[dict[str, Any]]:
    bbox = box(WEST, SOUTH, EAST, NORTH)
    out: list[dict[str, Any]] = []
    for f in features:
        if keep is not None and not keep(f.get("properties") or {}):
            continue
        if not f.get("geometry"):
            continue
        g = shape(f["geometry"])
        if not g.is_valid:
            g = g.buffer(0)
        c = g.intersection(bbox)
        if c.is_empty:
            continue
        c = set_precision(c, 1e-5)  # ~1 m; keeps the committed files small
        if c.is_empty:
            continue
        out.append({"type": "Feature", "properties": f.get("properties"), "geometry": mapping(c)})
    return out


def is_troute(p: dict[str, Any]) -> bool:
    return p.get("TYPE_CODE") == "RNAV" and p.get("LEVEL_") == "L"


def write(name: str, features: list[dict[str, Any]], source: str) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    doc = {
        "type": "FeatureCollection",
        "name": name,
        "source": f"FAA ADDS ArcGIS item {source}, clipped to {SOUTH},{WEST},{NORTH},{EAST}",
        "features": features,
    }
    path = OUT / name
    path.write_text(json.dumps(doc, separators=(",", ":")) + "\n")
    LOG.info("wrote %s: %d features, %.2f MB", path, len(features), path.stat().st_size / 1e6)


def load(item: str, cache: Path) -> list[dict[str, Any]]:
    cache.mkdir(parents=True, exist_ok=True)
    f = cache / f"{item}.geojson"
    if not f.exists():
        download(item, f)
    else:
        LOG.info("using cached %s", f)
    data = json.loads(f.read_text())
    feats: list[dict[str, Any]] = data["features"]
    LOG.info(
        "%s: %d features; property names: %s", item, len(feats), sorted(feats[0]["properties"])
    )
    return feats


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument(
        "--cache-dir",
        type=Path,
        default=Path("/tmp/skycheck-adds"),  # noqa: S108
        help="where the full national downloads are kept (never committed)",
    )
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    airspace = clip(load(CLASS_AIRSPACE, args.cache_dir))
    write("airspace.geojson", airspace, CLASS_AIRSPACE)
    routes = clip(load(ATS_ROUTE, args.cache_dir), keep=is_troute)
    write("troutes.geojson", routes, ATS_ROUTE)
    ids = sorted({str((f["properties"] or {}).get("IDENT", "?")) for f in routes})
    LOG.info("T-route idents in bbox: %s", ids)
    return 0


if __name__ == "__main__":
    sys.exit(main())
