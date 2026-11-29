"""Download NOAA LAMP's IEM archive once, one sequential request per station.

The archive stores only four cycles per day (00/06/12/18), despite operational
LAMP being hourly/subhourly. Files/manifest belong under ignored data/raw/iem/.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import time
from datetime import date
from pathlib import Path
from urllib.parse import urlencode

import httpx

from skycheck.clock import Clock, SystemClock
from skycheck.ml.weather_features import STATIONS

ENDPOINT = "https://mesonet.agron.iastate.edu/cgi-bin/request/mos.py"
MIN_REQUEST_INTERVAL_SECONDS = 1.1


def guidance_url(station: str, start: date, end: date) -> str:
    if station not in STATIONS or start >= end:
        raise ValueError("require a supported station and increasing dates")
    return (
        ENDPOINT
        + "?"
        + urlencode(
            {
                "station": station,
                "model": "LAV",
                "sts": f"{start}T00:00Z",
                "ets": f"{end}T00:00Z",
                "format": "csv",
            }
        )
    )


def fetch_guidance(start: date, end: date, output: Path, *, clock: Clock) -> dict[str, object]:
    output.mkdir(parents=True, exist_ok=True)
    manifest: dict[str, object] = {
        "source": "NOAA LAMP via Iowa Environmental Mesonet LAV archive",
        "retrieved_at": clock.now().isoformat(),
        "start": start.isoformat(),
        "end": end.isoformat(),
        "availability_assumption": "IEM stored runtime +90 min; no audited receipt timestamps",
    }
    files: list[dict[str, object]] = []
    with httpx.Client(timeout=180, headers={"User-Agent": "SkyCheck-I4-prototype/0.1"}) as client:
        last_request: float | None = None
        for station in STATIONS:
            if last_request is not None:
                time.sleep(max(0, MIN_REQUEST_INTERVAL_SECONDS - (time.monotonic() - last_request)))
            url = guidance_url(station, start, end)
            last_request = time.monotonic()
            target = output / f"lamp_{station}_{start:%Y%m%d}_{end:%Y%m%d}.csv"
            temporary = target.with_suffix(".csv.partial")
            digest = hashlib.sha256()
            with client.stream("GET", url) as response:
                response.raise_for_status()
                with temporary.open("wb") as stream:
                    for chunk in response.iter_bytes():
                        digest.update(chunk)
                        stream.write(chunk)
            with temporary.open(encoding="utf-8", newline="") as stream:
                reader = csv.DictReader(stream)
                if not {"station", "model", "runtime", "ftime"} <= set(reader.fieldnames or ()):
                    raise ValueError("IEM did not return the expected MOS CSV")
                rows = sum(1 for _ in reader)
                if rows == 0:
                    raise ValueError(f"IEM returned no archived LAMP guidance for {station}")
            temporary.replace(target)
            files.append(
                {
                    "station": station,
                    "url": url,
                    "file": target.name,
                    "bytes": target.stat().st_size,
                    "rows": rows,
                    "sha256": digest.hexdigest(),
                }
            )
            print(f"{station}: {rows} guidance rows -> {target}", flush=True)
    manifest["files"] = files
    destination = output / f"lamp_manifest_{start:%Y%m%d}_{end:%Y%m%d}.json"
    destination.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", type=date.fromisoformat, required=True)
    parser.add_argument("--end", type=date.fromisoformat, required=True)
    parser.add_argument("--output", type=Path, default=Path("data/raw/iem"))
    args = parser.parse_args()
    if args.start >= args.end:
        parser.error("--start must precede --end")
    fetch_guidance(args.start, args.end, args.output, clock=SystemClock())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
