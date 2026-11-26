"""Pull IEM history (METARs + summer PIREPs) for model training and the demo day.

Run from `services/api` (so the project's venv is used):

    uv run python ../../scripts/fetch_history.py
    uv run python ../../scripts/fetch_history.py --upload gs://BUCKET/raw/iem/

What it does (docs/data-sources.md, "Weather history: IEM"):

* ONE request for 2 years of ASOS METARs (routine + specials) at the 9 corridor
  stations: 9 stations x 2 years = 18 station-years (IEM limit: 1,000 per request).
* PIREPs within 1.5 deg of 28.2,-81.6 for June-September 2025, split into chunks
  of at most 120 days (IEM's limit), sleeping >= 1 s between requests (IEM: 1 req/s).
* Writes `data/raw/iem/` (git-ignored) plus a `manifest.json` with URLs, row
  counts, date coverage and SHA-256 hashes. `--upload` copies the files to GCS.

The User-Agent is a generic project string with no personal data.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import sys
import time
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlencode

import httpx

REPO_ROOT = Path(__file__).resolve().parents[1]
OUT_DIR = REPO_ROOT / "data" / "raw" / "iem"

USER_AGENT = "SkyCheck-I4-prototype/0.1 (hackathon prototype; one-time history pull)"
IEM = "https://mesonet.agron.iastate.edu/cgi-bin/request"

# IEM ids are the FAA 3-letter ids (KTPA -> TPA).
STATIONS = ["TPA", "LAL", "ISM", "MCO", "ORL", "MLB", "TIX", "GIF", "BOW"]
METAR_START = date(2024, 11, 1)
METAR_END = date(2026, 11, 1)  # exclusive

PIREP_START = date(2025, 6, 1)
PIREP_END = date(2025, 10, 1)  # exclusive: covers June-September
PIREP_CENTER = (28.2, -81.6)
PIREP_DEGREES = 1.5
PIREP_MAX_DAYS = 120

MIN_GAP_S = 1.1  # IEM asks for at most 1 request per second per IP
MAX_STATION_YEARS = 1000


@dataclass(frozen=True)
class Pull:
    name: str
    url: str
    path: Path


def _iso(d: date) -> str:
    return f"{d.isoformat()}T00:00Z"


def metar_url() -> str:
    years = (METAR_END - METAR_START).days / 365.25
    station_years = len(STATIONS) * years
    if station_years > MAX_STATION_YEARS:
        raise SystemExit(f"{station_years:.0f} station-years exceeds IEM's {MAX_STATION_YEARS}")
    params: list[tuple[str, str]] = [("station", s) for s in STATIONS]
    params += [
        ("data", "metar"),
        ("sts", _iso(METAR_START)),
        ("ets", _iso(METAR_END)),
        ("tz", "Etc/UTC"),
        ("format", "onlycomma"),
        ("report_type", "3"),  # routine
        ("report_type", "4"),  # specials
        ("latlon", "yes"),
    ]
    return f"{IEM}/asos.py?{urlencode(params)}"


def pirep_chunks(start: date, end: date, max_days: int = PIREP_MAX_DAYS) -> list[tuple[date, date]]:
    """Split [start, end) into near-equal windows of at most `max_days` days."""
    total = (end - start).days
    n = -(-total // max_days)  # ceil
    size = -(-total // n)
    chunks: list[tuple[date, date]] = []
    cur = start
    while cur < end:
        nxt = min(cur + timedelta(days=size), end)
        chunks.append((cur, nxt))
        cur = nxt
    return chunks


def pirep_url(sts: date, ets: date) -> str:
    params = {
        "sts": _iso(sts),
        "ets": _iso(ets),
        "artcc": "_ALL",
        "filter": "1",
        "lat": str(PIREP_CENTER[0]),
        "lon": str(PIREP_CENTER[1]),
        "degrees": str(PIREP_DEGREES),
        "fmt": "csv",
    }
    return f"{IEM}/gis/pireps.py?{urlencode(params)}"


def plan() -> list[Pull]:
    pulls = [
        Pull(
            "metar",
            metar_url(),
            OUT_DIR / f"asos_metar_{METAR_START:%Y%m%d}_{METAR_END:%Y%m%d}.csv",
        )
    ]
    for sts, ets in pirep_chunks(PIREP_START, PIREP_END):
        pulls.append(
            Pull(
                f"pirep_{sts:%Y%m%d}",
                pirep_url(sts, ets),
                OUT_DIR / f"pireps_{sts:%Y%m%d}_{ets:%Y%m%d}.csv",
            )
        )
    return pulls


def _summarize(path: Path, time_col: str, fmt: str, *, raw_quotes: bool) -> dict[str, object]:
    """Row count, first/last time and rows per station.

    IEM's PIREP CSV is not RFC 4180: report text holds bare `"` characters, so it
    is read with `quoting=csv.QUOTE_NONE` (`raw_quotes=True`). Only the first
    column (VALID) is used here; consumers must re-join REPORT from the middle
    columns if a report contains commas.
    """
    rows = 0
    first: str | None = None
    last: str | None = None
    per_station: dict[str, int] = {}
    with path.open(newline="") as fh:
        quoting = csv.QUOTE_NONE if raw_quotes else csv.QUOTE_MINIMAL
        reader = csv.DictReader(fh, quoting=quoting)
        for row in reader:
            rows += 1
            t = row.get(time_col) or ""
            if t:
                first = t if first is None or t < first else first
                last = t if last is None or t > last else last
            st = row.get("station")
            if st:
                per_station[st] = per_station.get(st, 0) + 1
    out: dict[str, object] = {"rows": rows, "first": first, "last": last, "time_format": fmt}
    if per_station:
        out["rows_per_station"] = dict(sorted(per_station.items()))
    return out


def fetch(client: httpx.Client, pull: Pull) -> dict[str, object]:
    print(f"GET {pull.url}", file=sys.stderr)
    t0 = time.monotonic()
    with client.stream("GET", pull.url) as resp:
        resp.raise_for_status()
        pull.path.parent.mkdir(parents=True, exist_ok=True)
        h = hashlib.sha256()
        with pull.path.open("wb") as fh:
            for chunk in resp.iter_bytes():
                h.update(chunk)
                fh.write(chunk)
    head = pull.path.read_bytes()[:200]
    if head.lstrip().startswith(b"<") or b"ERROR" in head.upper()[:20]:
        raise SystemExit(f"{pull.name}: IEM returned an error page: {head!r}")
    if pull.name == "metar":
        summary = _summarize(pull.path, "valid", "YYYY-MM-DD HH:MM UTC", raw_quotes=False)
    else:
        summary = _summarize(pull.path, "VALID", "YYYYMMDDHHMM UTC", raw_quotes=True)
    return {
        "name": pull.name,
        "url": pull.url,
        "file": pull.path.name,
        "bytes": pull.path.stat().st_size,
        "sha256": h.hexdigest(),
        "seconds": round(time.monotonic() - t0, 1),
        **summary,
    }


def upload(prefix: str, files: list[Path]) -> None:
    """Copy files to `gs://bucket/some/prefix/` with google-cloud-storage."""
    from google.cloud import storage  # imported lazily: only needed with --upload

    if not prefix.startswith("gs://"):
        raise SystemExit("--upload must look like gs://bucket/raw/iem/")
    bucket_name, _, key_prefix = prefix.removeprefix("gs://").partition("/")
    if key_prefix and not key_prefix.endswith("/"):
        key_prefix += "/"
    bucket = storage.Client().bucket(bucket_name)
    for f in files:
        blob = bucket.blob(f"{key_prefix}{f.name}")
        blob.upload_from_filename(str(f))
        print(f"uploaded gs://{bucket_name}/{blob.name}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--upload", metavar="GS_PREFIX", help="e.g. gs://BUCKET/raw/iem/")
    ap.add_argument("--dry-run", action="store_true", help="print the request plan only")
    ap.add_argument(
        "--skip-existing", action="store_true", help="do not re-download files that exist"
    )
    args = ap.parse_args(argv)

    pulls = plan()
    if args.dry_run:
        for p in pulls:
            print(p.name, p.url)
        return 0

    manifest_path = OUT_DIR / "manifest.json"
    old: dict[str, dict[str, object]] = {}
    if manifest_path.exists():
        old = {e["name"]: e for e in json.loads(manifest_path.read_text())["pulls"]}

    entries: list[dict[str, object]] = []
    last_request = 0.0
    with httpx.Client(
        headers={"User-Agent": USER_AGENT},
        timeout=httpx.Timeout(30.0, read=900.0),
        follow_redirects=True,
    ) as client:
        for p in pulls:
            if args.skip_existing and p.path.exists() and p.name in old:
                entries.append(old[p.name])
                continue
            wait = MIN_GAP_S - (time.monotonic() - last_request)
            if wait > 0:
                time.sleep(wait)
            entry = fetch(client, p)
            last_request = time.monotonic()
            print(json.dumps({k: entry[k] for k in ("name", "rows", "first", "last")}))
            entries.append(entry)

    # One-off script, not the service: wall clock is fine (AGENTS.md §6 covers skycheck/).
    fetched_at = datetime.now(UTC)  # noqa: TID251
    manifest = {
        "fetched_at": fetched_at.isoformat(timespec="seconds"),
        "user_agent": USER_AGENT,
        "stations": STATIONS,
        "pulls": entries,
    }
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n")
    print(f"wrote {manifest_path}", file=sys.stderr)

    if args.upload:
        upload(args.upload, [p.path for p in pulls] + [manifest_path])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
