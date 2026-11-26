"""Screen the IEM METAR history for the demo day (build plan M0, ADR 0001).

Run from the repo root:

    uv run --project services/api python -m models.demo_day.screen
    uv run --project services/api python -m models.demo_day.screen --fixture 2025-07-14

A candidate is a summer afternoon (2-6 p.m. America/New_York) where a
thunderstorm crosses I-4:

* required: TS or VCTS at KLAL in the window, and TS at KTPA or KMCO within
  +-2 h of a KLAL TS/VCTS report;
* favoured: KLAL below VFR minimums in the window while every station was
  VFR earlier (so segment colors change during the afternoon), a monotonic
  west->east or east->west order of first-TS times, TS at many stations, and
  complete reporting at the key stations.

The score is a ranking aid for humans, not a model. It is deterministic.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from bisect import bisect_left, bisect_right
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from models.common.metar import Metar, MetarParseError, parse_metar
from skycheck.core import thresholds

REPO_ROOT = Path(__file__).resolve().parents[2]
RAW = REPO_ROOT / "data" / "raw" / "iem" / "asos_metar_20241101_20261101.csv"
FIXTURE = REPO_ROOT / "data" / "fixtures" / "demo-day" / "metar.csv"
LOCAL = ZoneInfo("America/New_York")

# SCREENING ONLY: values come from the single source of truth (safety rule 9).
# NOTE: `below` below treats a missing value as "not below". That is acceptable for
# ranking days, and must NEVER be copied into core/ (rule 2: unknown means red).
SCREEN_MIN_VIS_SM = float(thresholds.VIS_MIN.value)
SCREEN_MIN_CEIL_FT = float(thresholds.CEIL_MIN.value)

STATIONS = ["TPA", "LAL", "GIF", "BOW", "ISM", "MCO", "ORL", "TIX", "MLB"]
# West -> east order along I-4 (longitude from docs/data-sources.md).
LON = {
    "TPA": -82.53325,
    "LAL": -82.01900,
    "BOW": -81.78344,
    "GIF": -81.75331,
    "ISM": -81.43708,
    "ORL": -81.33293,
    "MCO": -81.30899,
    "TIX": -80.79923,
    "MLB": -80.64525,
}
SUMMER_MONTHS = (6, 7, 8, 9)
WINDOW_LOCAL = (time(14, 0), time(18, 0))  # 2-6 p.m. local
# Demo script step 3 (docs/build-plan.md): flight at 2:40 p.m. local, storm at Lakeland
# about +30..+90 min later. "Demo fit" = corridor quiet at 2:40, KLAL hazard in that slot.
DEMO_BRIEF_LOCAL = time(14, 40)
DEMO_LAL_HAZARD_LOCAL = (time(15, 0), time(16, 10))
CONTEXT = timedelta(hours=2)
KEY_STATIONS = ("TPA", "LAL", "MCO")
# Safety rule 2 (AGENTS.md): a station whose latest METAR is > 90 min old, or lacks
# visibility or sky condition, makes its segments red NO_DATA. A demo day where that
# happens all afternoon cannot show "mostly green", so the screen measures it.
STALE_AFTER = timedelta(minutes=thresholds.METAR_MAX_AGE.value)
NODATA_STEP = timedelta(minutes=5)
# Stations along I-4 itself (the coast stations MLB/TIX get sea-breeze storms of their own).
I4_INLAND = ("TPA", "LAL", "BOW", "GIF", "ISM", "ORL", "MCO")
DIRECTION_RHO = 0.7  # |Spearman rho| between longitude and first-TS time


@dataclass(frozen=True)
class Obs:
    station: str
    valid: datetime  # UTC
    m: Metar

    @property
    def below(self) -> bool:
        """Below VFR minimums for screening; missing vis/sky does NOT count as below here."""
        vis = self.m.visibility_sm
        ceil = self.m.ceiling_ft
        return (vis is not None and vis < SCREEN_MIN_VIS_SM) or (
            ceil is not None and ceil < SCREEN_MIN_CEIL_FT
        )

    @property
    def ts(self) -> bool:
        return self.m.has_ts

    @property
    def ts_or_vc(self) -> bool:
        return self.m.has_ts or self.m.has_vcts


@dataclass
class Candidate:
    day: date
    score: float = 0.0
    lal_ts_times: list[str] = field(default_factory=list)
    partner_ts: dict[str, list[str]] = field(default_factory=dict)
    lal_below_minutes: int = 0
    lal_first_below: str | None = None
    all_vfr_before: bool = False
    first_ts: dict[str, str] = field(default_factory=dict)
    direction: str = "none"
    direction_rho: float | None = None
    ts_stations: list[str] = field(default_factory=list)
    below_stations: list[str] = field(default_factory=list)
    key_station_gaps_h: dict[str, float] = field(default_factory=dict)
    hazard_at_brief: list[str] = field(default_factory=list)  # stations TS/VCTS/below at 2:40
    lal_first_hazard: str | None = None
    demo_fit: bool = False
    nodata_minutes: dict[str, int] = field(default_factory=dict)  # rule-2 NO_DATA, see below
    timeline: dict[str, list[str]] = field(default_factory=dict)


def load(path: Path = RAW) -> dict[str, list[Obs]]:
    by_station: dict[str, list[Obs]] = defaultdict(list)
    bad = 0
    with path.open(newline="") as fh:
        for row in csv.DictReader(fh):
            valid = datetime.strptime(row["valid"], "%Y-%m-%d %H:%M").replace(tzinfo=UTC)
            try:
                m = parse_metar(row["metar"], valid)
            except MetarParseError:
                bad += 1
                continue
            by_station[row["station"]].append(Obs(row["station"], valid, m))
    for obs in by_station.values():
        obs.sort(key=lambda o: o.valid)
    print(f"loaded {sum(map(len, by_station.values()))} METARs, {bad} unreadable", file=sys.stderr)
    return by_station


def _hhmm(t: datetime) -> str:
    return t.strftime("%H%MZ")


def _window(day: date) -> tuple[datetime, datetime]:
    start = datetime.combine(day, WINDOW_LOCAL[0], LOCAL).astimezone(UTC)
    end = datetime.combine(day, WINDOW_LOCAL[1], LOCAL).astimezone(UTC)
    return start, end


def _between(obs: list[Obs], a: datetime, b: datetime) -> list[Obs]:
    """Reports with a <= valid < b (`obs` is sorted by time)."""
    lo = bisect_left(obs, a, key=lambda o: o.valid)
    hi = bisect_left(obs, b, key=lambda o: o.valid)
    return obs[lo:hi]


def _max_gap_h(obs: list[Obs], a: datetime, b: datetime) -> float:
    times = [a] + [o.valid for o in obs] + [b]
    return max((t2 - t1).total_seconds() / 3600 for t1, t2 in zip(times, times[1:], strict=False))


def _rank(xs: list[float]) -> list[float]:
    order = sorted(range(len(xs)), key=lambda i: xs[i])
    ranks = [0.0] * len(xs)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and xs[order[j + 1]] == xs[order[i]]:
            j += 1
        for k in range(i, j + 1):
            ranks[order[k]] = (i + j) / 2
        i = j + 1
    return ranks


def _spearman(pts: list[tuple[float, str]]) -> float | None:
    """Spearman rho between longitude and first-TS time ("HHMMZ", same UTC day)."""
    if len(pts) < 3:
        return None
    rx = _rank([p[0] for p in pts])
    ry = _rank([float(p[1][:4]) for p in pts])
    mx, my = sum(rx) / len(rx), sum(ry) / len(ry)
    cov = sum((a - mx) * (b - my) for a, b in zip(rx, ry, strict=True))
    vx = sum((a - mx) ** 2 for a in rx) ** 0.5
    vy = sum((b - my) ** 2 for b in ry) ** 0.5
    return None if vx == 0 or vy == 0 else round(cov / (vx * vy), 2)


def _summary(o: Obs) -> str:
    m = o.m
    vis = "M" if m.visibility_sm is None else f"{m.visibility_sm:g}"
    ceil = "-" if m.ceiling_ft is None else str(m.ceiling_ft)
    wx = " ".join(m.weather) or "-"
    flags = []
    if o.below:
        flags.append("BELOW")
    if m.cb_tcu:
        flags.append("CB/TCU")
    tag = f" [{' '.join(flags)}]" if flags else ""
    return f"{_hhmm(o.valid)} vis {vis} ceil {ceil} wx {wx}{tag}"


def evaluate(day: date, data: dict[str, list[Obs]]) -> Candidate | None:
    w0, w1 = _window(day)
    lal = _between(data.get("LAL", []), w0, w1)
    lal_ts = [o for o in lal if o.ts_or_vc]
    if not lal_ts:
        return None

    partner: dict[str, list[str]] = {}
    for st in ("TPA", "MCO"):
        obs = _between(data.get(st, []), w0 - CONTEXT, w1 + CONTEXT)
        hits = [o for o in obs if o.ts and any(abs(o.valid - x.valid) <= CONTEXT for x in lal_ts)]
        if hits:
            partner[st] = [_hhmm(o.valid) for o in hits]
    if not partner:
        return None

    c = Candidate(day=day)
    c.lal_ts_times = [_hhmm(o.valid) + ("" if o.ts else "(VC)") for o in lal_ts]
    c.partner_ts = partner

    # KLAL below minimums: minutes until the next report, capped at 60.
    lal_ext = _between(data.get("LAL", []), w0, w1 + timedelta(hours=1))
    for o, nxt in zip(lal_ext, lal_ext[1:] + [None], strict=False):
        if o.valid >= w1 or not o.below:
            continue
        end = min(nxt.valid if nxt else o.valid + timedelta(hours=1), w1)
        c.lal_below_minutes += min(60, int((end - o.valid).total_seconds() // 60))
        c.lal_first_below = c.lal_first_below or _hhmm(o.valid)

    # Every station VFR (and not TS) in the 2 h before the window opens.
    before_ok = True
    for st in STATIONS:
        pre = _between(data.get(st, []), w0 - CONTEXT, w0)
        if any(o.below or o.ts for o in pre):
            before_ok = False
    c.all_vfr_before = before_ok

    # Storm progression and spread across the corridor (window +- 2 h).
    for st in STATIONS:
        obs = _between(data.get(st, []), w0 - CONTEXT, w1 + CONTEXT)
        ts = [o for o in obs if o.ts_or_vc]
        if ts:
            c.first_ts[st] = _hhmm(ts[0].valid)
            c.ts_stations.append(st)
        if any(o.below for o in _between(obs, w0, w1 + CONTEXT)):
            c.below_stations.append(st)
        key = [o for o in obs if o.ts_or_vc or o.below or o.m.cb_tcu]
        c.timeline[st] = [_summary(o) for o in key[:8]]
    pts = [(LON[st], t) for st, t in c.first_ts.items() if st in I4_INLAND]
    c.direction_rho = _spearman(pts)
    if len(pts) >= 4 and c.direction_rho is not None:
        if c.direction_rho >= DIRECTION_RHO:
            c.direction = "west->east"
        elif c.direction_rho <= -DIRECTION_RHO:
            c.direction = "east->west"

    for st in KEY_STATIONS:
        obs = _between(data.get(st, []), w0 - CONTEXT, w1 + CONTEXT)
        c.key_station_gaps_h[st] = round(_max_gap_h(obs, w0 - CONTEXT, w1 + CONTEXT), 2)

    # Demo fit: latest report at each station as of 2:40 p.m. local.
    brief = datetime.combine(day, DEMO_BRIEF_LOCAL, LOCAL).astimezone(UTC)
    for st in STATIONS:
        prior = _between(data.get(st, []), brief - STALE_AFTER, brief + timedelta(seconds=1))
        if prior and (prior[-1].below or prior[-1].ts_or_vc):
            c.hazard_at_brief.append(st)
    lal_haz = [o for o in _between(data.get("LAL", []), w0, w1) if o.below or o.ts_or_vc]
    if lal_haz:
        c.lal_first_hazard = _hhmm(lal_haz[0].valid)
        h0 = datetime.combine(day, DEMO_LAL_HAZARD_LOCAL[0], LOCAL).astimezone(UTC)
        h1 = datetime.combine(day, DEMO_LAL_HAZARD_LOCAL[1], LOCAL).astimezone(UTC)
        c.demo_fit = not c.hazard_at_brief and h0 <= lal_haz[0].valid <= h1

    # Minutes in [window start - 1 h, window end) each station would be NO_DATA.
    t = w0 - timedelta(hours=1)
    while t < w1:
        for st in STATIONS:
            obs = data.get(st, [])
            idx = bisect_right(obs, t, key=lambda o: o.valid)
            latest = obs[idx - 1] if idx else None
            nodata = (
                latest is None
                or t - latest.valid > STALE_AFTER
                or latest.m.visibility_sm is None
                or latest.m.sky is None
            )
            if nodata:
                c.nodata_minutes[st] = c.nodata_minutes.get(st, 0) + 5
        t += NODATA_STEP

    # Ranking score (documented in ADR 0001).
    score = 0.0
    score += 3.0 if any(o.ts for o in lal_ts) else 1.0  # TS at KLAL beats VCTS only
    score += 1.0 * len(partner)  # TPA and/or MCO
    score += 3.0 if c.lal_below_minutes > 0 else 0.0
    score += min(c.lal_below_minutes, 120) / 60.0
    score += 2.0 if c.all_vfr_before else 0.0
    score += 2.0 if c.direction != "none" else 0.0
    score += 0.5 * len(c.ts_stations)
    score += 0.25 * len(c.below_stations)
    score += 3.0 if c.demo_fit else 0.0
    score -= min(6.0, sum(c.nodata_minutes.values()) / 60.0)
    score -= 2.0 * sum(1 for g in c.key_station_gaps_h.values() if g > 1.5)
    c.score = round(score, 2)
    return c


def screen(data: dict[str, list[Obs]]) -> list[Candidate]:
    days = sorted(
        {o.valid.astimezone(LOCAL).date() for o in data.get("LAL", [])},
    )
    out = [c for d in days if d.month in SUMMER_MONTHS and (c := evaluate(d, data)) is not None]
    return sorted(out, key=lambda c: (-c.score, c.day))


def write_fixture(day: date, path: Path = FIXTURE, src: Path = RAW) -> int:
    """Copy the raw IEM rows for 12Z on `day` to 04Z the next day (all stations)."""
    a = datetime.combine(day, time(12, 0), UTC)
    b = a + timedelta(hours=16)
    path.parent.mkdir(parents=True, exist_ok=True)
    n = 0
    with src.open(newline="") as fin, path.open("w", newline="") as fout:
        reader = csv.DictReader(fin)
        assert reader.fieldnames is not None
        writer = csv.DictWriter(fout, fieldnames=reader.fieldnames, lineterminator="\n")
        writer.writeheader()
        rows = [
            r
            for r in reader
            if a <= datetime.strptime(r["valid"], "%Y-%m-%d %H:%M").replace(tzinfo=UTC) <= b
        ]
        rows.sort(key=lambda r: (r["valid"], r["station"]))
        for r in rows:
            writer.writerow(r)
            n += 1
    return n


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--top", type=int, default=10)
    ap.add_argument("--json", type=Path, help="write all candidates as JSON here")
    ap.add_argument("--fixture", type=date.fromisoformat, help="write the fixture CSV for DATE")
    args = ap.parse_args(argv)

    if args.fixture:
        n = write_fixture(args.fixture)
        print(f"wrote {n} rows to {FIXTURE} ({FIXTURE.stat().st_size} bytes)")
        return 0

    data = load()
    cands = screen(data)
    print(f"{len(cands)} candidate afternoons", file=sys.stderr)
    for c in cands[: args.top]:
        print(
            f"{c.day} score={c.score:5.2f} LAL={','.join(c.lal_ts_times)} "
            f"partner={c.partner_ts} below_min={c.lal_below_minutes} "
            f"vfr_before={c.all_vfr_before} dir={c.direction}({c.direction_rho}) "
            f"nodata={c.nodata_minutes} fit={c.demo_fit} haz@1440={c.hazard_at_brief} "
            f"lal_haz={c.lal_first_hazard} "
            f"first_ts={c.first_ts} "
            f"gaps={c.key_station_gaps_h}"
        )
    if args.json:
        args.json.write_text(json.dumps([c.__dict__ for c in cands], default=str, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
