"""Build the demo-day replay pack (18 June 2026) in the recorder's on-disk layout.

    <out>/<YYYY-MM-DD>/<feed>/<HHMMSS>Z.json.gz      (gzip'd `RawFetch` JSON, mtime=0)

`ReplaySource(<out>)` reads it directly, and every payload has the SAME format the live
aviationweather.gov / OpenSky APIs return, so one parser path handles live and replay.
Every `RawFetch.url` starts with `archive:` and says where the data came from, so a replayed
snapshot can never be mistaken for a live fetch.

Stages (run from the repo root; sources and output are under `data/fixtures/demo-day/`):

    uv run --project services/api python scripts/build_demo_day.py fetch
        IEM TAF text (AFOS), PIREP csv, CWA shapefile -> data/fixtures/demo-day/sources/
        (one request per second, generic User-Agent, skipped when the file already exists)
    uv run --project services/api python scripts/build_demo_day.py fetch-adsb --adsb-dir DIR
        adsb.lol globe_history release parts (about 3.7 GB per UTC day) -> DIR (not the repo)
    uv run --project services/api python scripts/build_demo_day.py extract-traffic \\
            --adsb-dir DIR --tracks DIR/tracks.json.gz
        streams the tars in memory (nothing is unpacked to disk), keeps only aircraft points
        inside the corridor bbox -> one compact tracks file
    uv run --project services/api python scripts/build_demo_day.py build --tracks DIR/tracks.json.gz
        builds the pack from the committed sources (+ tracks for traffic)
    uv run --project services/api python scripts/build_demo_day.py stats --tracks DIR/tracks.json.gz

`build` is deterministic: same sources -> identical bytes (fixed gzip mtime, sorted keys, no
wall clock). Rules for what a snapshot at time t may contain: only data that exists at t
(METAR observed <= t within 4 h, the newest TAF issued <= t and still valid, PIREPs observed
<= t within 90 min, CWAs issued <= t and not expired, traffic points <= t and at most 30 s old).
Nothing is invented: a feed with no public archive gets explicit failed snapshots.
"""

from __future__ import annotations

import argparse
import bisect
import csv
import gzip
import io
import json
import math
import multiprocessing
import re
import struct
import sys
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import zlib
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "services" / "api"))
sys.path.insert(0, str(REPO))

from models.common.metar import MetarParseError, parse_metar  # noqa: E402

from skycheck.ingest.raw import RawFetch, failed  # noqa: E402
from skycheck.ingest.storage import encode, key_for  # noqa: E402

DEMO = REPO / "data" / "fixtures" / "demo-day"
SOURCES = DEMO / "sources"
DEFAULT_OUT = DEMO / "recordings"
USER_AGENT = "SkyCheck-I4-hackathon-prototype"  # generic: no personal data
DAY = "2026-06-18"
START = datetime(2026, 6, 18, 12, 0, tzinfo=UTC)
END = datetime(2026, 6, 19, 4, 0, tzinfo=UTC)
WEATHER_STEP = timedelta(minutes=5)
TRAFFIC_STEP = timedelta(seconds=60)
BBOX = (27.5, -82.8, 28.9, -80.4)  # south, west, north, east: same as the live feeds
STATIONS = ("KTPA", "KLAL", "KISM", "KMCO", "KORL", "KMLB", "KTIX", "KGIF", "KBOW")
TAF_STATIONS = ("KTPA", "KLAL", "KISM", "KMCO", "KORL", "KMLB", "KTIX")  # GIF and BOW have none
METAR_LOOKBACK = timedelta(hours=4)  # the live request is `hours=4` (weather model history)
PIREP_LOOKBACK = timedelta(minutes=90)
TRAFFIC_MAX_POINT_AGE = 30.0  # seconds: a trace point older than this is not "current"
STX = (-81.810639, 28.127826)  # lon, lat of the STX corridor entry/exit point
IEM = "https://mesonet.agron.iastate.edu"
ADSB_RELEASE = "v2026.06.18-planes-readsb-prod-0"
ADSB_NEXT_RELEASE = "v2026.06.19-planes-readsb-prod-0"
ADSB_REPO = "adsblol/globe_history_2026"
ATTRIBUTION = "© adsb.lol contributors, ODbL"
GAIRMET_ERROR = (
    "gairmet: not archived for replay date 2026-06-18 "
    "(no public G-AIRMET archive found: IEM has none and aviationweather.gov keeps no history)"
)


def iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def frange(start: datetime, end: datetime, step: timedelta) -> Iterator[datetime]:
    t = start
    while t <= end:
        yield t
        t += step


def dump(obj: Any) -> str:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)


# ---------------------------------------------------------------------------------- METAR
def _fmt_vis(sm: float | None, less: bool, greater: bool) -> str | float | int | None:
    if sm is None:
        return None
    if greater or sm >= 10:
        return f"{int(sm)}+" if sm == int(sm) else f"{sm}+"
    if less:
        return f"M{sm:g}"
    return int(sm) if sm == int(sm) else round(sm, 3)


def metar_object(
    station: str, valid: datetime, lat: float, lon: float, text: str
) -> dict[str, Any]:
    """IEM METAR text -> the aviationweather.gov JSON shape (`rawOb` stays the archive text)."""
    m = parse_metar(text, ref_time=valid)
    obs = m.observed_at or valid
    o: dict[str, Any] = {
        "icaoId": m.station,
        "obsTime": int(obs.timestamp()),
        "reportTime": iso(obs),
    }
    if m.temp_c is not None:
        o["temp"] = m.temp_c
    if m.dewpoint_c is not None:
        o["dewp"] = m.dewpoint_c
    if m.wind_dir_deg is not None:
        o["wdir"] = m.wind_dir_deg
    elif m.wind_variable:
        o["wdir"] = "VRB"
    if m.wind_speed_kt is not None:
        o["wspd"] = m.wind_speed_kt
    if m.wind_gust_kt is not None:
        o["wgst"] = m.wind_gust_kt
    vis = _fmt_vis(m.visibility_sm, m.visibility_less_than, m.visibility_greater_than)
    o["visib"] = vis  # None stays null: missing visibility is NO_DATA downstream (rule 2)
    if m.altimeter_inhg is not None:
        o["altim"] = round(m.altimeter_inhg * 33.8639, 1)
    o["metarType"] = "SPECI" if m.report_type == "SPECI" else "METAR"
    o["rawOb"] = text
    o["lat"] = lat
    o["lon"] = lon
    if m.weather:
        o["wxString"] = " ".join(m.weather)
    clouds: list[dict[str, Any]] = []
    if m.sky is not None:
        if not m.sky:
            clouds = [{"cover": "SKC" if " SKC" in f" {text} " else "CLR", "base": None}]
        for layer in m.sky:
            c: dict[str, Any] = {"cover": layer.cover, "base": layer.height_ft}
            if layer.cloud_type:
                c["type"] = layer.cloud_type
            clouds.append(c)
    o["clouds"] = clouds  # [] = sky group missing -> NO_DATA downstream
    return o


def load_metars(path: Path) -> tuple[list[dict[str, Any]], list[str]]:
    """All METAR objects of the committed IEM extract, sorted by (time, station), plus rejects."""
    out: list[dict[str, Any]] = []
    rejects: list[str] = []
    seen: set[tuple[str, str]] = set()
    with path.open(newline="") as f:
        for row in csv.DictReader(f):
            text = row["metar"].strip()
            valid = datetime.strptime(row["valid"], "%Y-%m-%d %H:%M").replace(tzinfo=UTC)
            key = (row["station"], text)
            if key in seen:
                continue
            seen.add(key)
            try:
                out.append(
                    metar_object(row["station"], valid, float(row["lat"]), float(row["lon"]), text)
                )
            except MetarParseError as exc:
                rejects.append(f"{text!r}: {exc}")
    out.sort(key=lambda o: (o["obsTime"], o["icaoId"], o["rawOb"]))
    return out, rejects


def metar_snapshot(metars: list[dict[str, Any]], t: datetime) -> list[dict[str, Any]]:
    lo, hi = (t - METAR_LOOKBACK).timestamp(), t.timestamp()
    return [m for m in metars if lo < m["obsTime"] <= hi]


# ---------------------------------------------------------------------------------- TAF
_TAF_RE = re.compile(
    r"\bTAF\s+(?:(AMD|COR)\s+)?([A-Z]{4})\s+(\d{6})Z\s+(\d{4})/(\d{4})\s+(.*?)=", re.S
)
_WIND = re.compile(r"^(VRB|\d{3})(\d{2,3})(?:G(\d{2,3}))?KT$")
_SKY = re.compile(r"^(FEW|SCT|BKN|OVC)(\d{3})(CB|TCU)?$")
_WX = re.compile(r"^[-+]?[A-Z]{2,8}$")
_NOT_WX = {"TEMPO", "BECMG", "NSW", "SKC", "CLR", "NSC", "AMD", "COR", "NIL", "CNL"}
_PERIOD = re.compile(r"^(\d{2})(\d{2})/(\d{2})(\d{2})$")


def _day_hour(issue: datetime, day: int, hour: int, minute: int = 0) -> datetime:
    base = issue.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if day < issue.day - 20:  # next month (day numbers wrap)
        base = (base + timedelta(days=32)).replace(day=1)
    return base + timedelta(days=day - 1, hours=hour, minutes=minute)


def _decode_group(tokens: list[str]) -> dict[str, Any]:
    g: dict[str, Any] = {
        "wdir": None, "wspd": None, "wgst": None, "visib": None, "wxString": None,
        "clouds": [], "vertVis": None,
    }  # fmt: skip
    wx: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if (w := _WIND.match(tok)) is not None:
            g["wdir"] = None if w.group(1) == "VRB" else int(w.group(1))
            g["wspd"] = int(w.group(2))
            g["wgst"] = int(w.group(3)) if w.group(3) else None
        elif tok.endswith("SM") and (v := re.fullmatch(r"(P?)(\d+)(?:/(\d+))?SM", tok)):
            if v.group(3):
                whole = 0.0
                if i > 0 and tokens[i - 1].isdigit():
                    whole = float(tokens[i - 1])
                g["visib"] = whole + int(v.group(2)) / int(v.group(3))
            else:
                g["visib"] = f"{v.group(2)}+" if v.group(1) else int(v.group(2))
        elif (c := _SKY.match(tok)) is not None:
            layer: dict[str, Any] = {"cover": c.group(1), "base": int(c.group(2)) * 100}
            layer["type"] = c.group(3)
            g["clouds"].append(layer)
        elif tok.startswith("VV") and tok[2:].isdigit():
            g["vertVis"] = int(tok[2:]) * 100
        elif tok in ("SKC", "CLR", "NSC"):
            g["clouds"].append({"cover": tok, "base": None, "type": None})
        elif (
            tok not in _NOT_WX and _WX.match(tok) and not tok.startswith(("FM", "PROB", "TX", "TN"))
        ):
            wx.append(tok)
        i += 1
    g["wxString"] = " ".join(wx) or None
    return g


def decode_taf(text: str, ref: datetime) -> dict[str, Any] | None:
    """One AFOS TAF product -> the aviationweather.gov JSON TAF object (best-effort `fcsts`)."""
    m = _TAF_RE.search(text)
    if m is None:
        return None
    kind, icao, issued, vfrom, vto, body = m.groups()
    issue = _day_hour(ref, int(issued[:2]), int(issued[2:4]), int(issued[4:6]))
    vf = _day_hour(issue, int(vfrom[:2]), int(vfrom[2:]))
    vt = _day_hour(issue, int(vto[:2]), int(vto[2:]))
    tokens = " ".join(body.split()).split(" ")
    # split into change groups: base, FMddhhmm, TEMPO/BECMG/PROBnn [TEMPO] ddhh/ddhh
    groups: list[dict[str, Any]] = [
        {"change": None, "prob": None, "start": vf, "end": None, "tok": []}
    ]
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if re.fullmatch(r"FM\d{6}", tok):
            groups.append({"change": "FM", "prob": None,
                           "start": _day_hour(issue, int(tok[2:4]), int(tok[4:6]), int(tok[6:8])),
                           "end": None, "tok": []})  # fmt: skip
        elif tok in ("TEMPO", "BECMG") or re.fullmatch(r"PROB(30|40)", tok):
            prob = int(tok[4:]) if tok.startswith("PROB") else None
            change = tok
            if prob and i + 1 < len(tokens) and tokens[i + 1] == "TEMPO":
                change = "TEMPO"
                i += 1
            elif prob:
                change = "PROB"
            pm = _PERIOD.match(tokens[i + 1]) if i + 1 < len(tokens) else None
            if pm is None:
                i += 1
                continue
            groups.append({"change": change, "prob": prob,
                           "start": _day_hour(issue, int(pm.group(1)), int(pm.group(2))),
                           "end": _day_hour(issue, int(pm.group(3)), int(pm.group(4))),
                           "tok": []})  # fmt: skip
            i += 1
        else:
            groups[-1]["tok"].append(tok)
        i += 1
    base_like = [g for g in groups if g["change"] in (None, "FM")]
    for idx, g in enumerate(base_like):
        g["end"] = base_like[idx + 1]["start"] if idx + 1 < len(base_like) else vt
    fcsts = []
    for g in groups:
        d = _decode_group(g["tok"])
        fcsts.append({
            "timeFrom": int(g["start"].timestamp()),
            "timeTo": int(g["end"].timestamp()),
            "timeBec": int(g["end"].timestamp()) if g["change"] == "BECMG" else None,
            "fcstChange": g["change"],
            "probability": g["prob"],
            **d,
        })  # fmt: skip
    raw = ("TAF " + (kind + " " if kind else "") + icao + " " + issued + "Z "
           + f"{vfrom}/{vto} " + " ".join(body.split()))  # fmt: skip
    return {
        "icaoId": icao,
        "issueTime": iso(issue),
        "bulletinTime": iso(issue),
        "validTimeFrom": int(vf.timestamp()),
        "validTimeTo": int(vt.timestamp()),
        "rawTAF": raw,
        "remarks": kind or None,
        "fcsts": fcsts,
    }


def load_tafs(src: Path) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for icao in TAF_STATIONS:
        path = src / f"taf_{icao}.txt"
        if not path.exists():
            continue
        text = path.read_text()
        for product in re.split(r"\x01|\n\n\n+", text):
            if "TAF" not in product:
                continue
            taf = decode_taf(product, START)
            if taf is not None and taf["icaoId"] == icao:
                out.append(taf)
    out.sort(key=lambda o: (o["issueTime"], o["icaoId"]))
    return out


def taf_snapshot(tafs: list[dict[str, Any]], t: datetime) -> list[dict[str, Any]]:
    """The newest TAF per station that was issued at or before t and is still valid."""
    now_s = int(t.timestamp())
    best: dict[str, dict[str, Any]] = {}
    for taf in tafs:  # sorted by issue time, so later ones win
        if parse_iso(taf["issueTime"]) <= t and taf["validTimeTo"] > now_s:
            best[taf["icaoId"]] = taf
    return [best[k] for k in sorted(best)]


def parse_iso(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(UTC)


# ---------------------------------------------------------------------------------- PIREP
def in_bbox(lat: float, lon: float) -> bool:
    return BBOX[0] <= lat <= BBOX[2] and BBOX[1] <= lon <= BBOX[3]


def load_pireps(path: Path) -> list[dict[str, Any]]:
    feats: list[dict[str, Any]] = []
    seen: set[str] = set()
    with path.open(newline="") as f:
        for row in csv.DictReader(f):
            try:
                lat, lon = float(row["LAT"]), float(row["LON"])
            except ValueError:
                continue
            if not in_bbox(lat, lon) or row["REPORT"] in seen:
                continue
            seen.add(row["REPORT"])
            obs = datetime.strptime(row["VALID"], "%Y%m%d%H%M").replace(tzinfo=UTC)
            props: dict[str, Any] = {
                "icaoId": "",
                "rawOb": row["REPORT"],
                "airepType": "Urgent PIREP" if row["URGENT"] == "T" else "PIREP",
                "acType": row["AIRCRAFT"],
                "receiptTime": iso(obs),  # IEM has no receipt time: the observation minute
                "obsTime": iso(obs),
            }
            if row["FL"] not in ("None", ""):
                props["fltlvl"] = int(float(row["FL"]) // 100)
            feats.append({
                "type": "Feature",
                "properties": props,
                "geometry": {"type": "Point", "coordinates": [round(lon, 4), round(lat, 4)]},
            })  # fmt: skip
    feats.sort(key=lambda f: (f["properties"]["obsTime"], f["properties"]["rawOb"]))
    return feats


def pirep_snapshot(feats: list[dict[str, Any]], t: datetime) -> dict[str, Any]:
    keep = [
        f for f in feats
        if t - PIREP_LOOKBACK <= parse_iso(f["properties"]["obsTime"]) <= t
    ]  # fmt: skip
    return {"type": "FeatureCollection", "features": keep}


# ---------------------------------------------------------------------------------- CWA
def read_dbf(data: bytes) -> list[dict[str, str]]:
    n, header_len, rec_len = struct.unpack("<IHH", data[4:12])
    fields: list[tuple[str, int]] = []
    off = 32
    while data[off] != 0x0D:
        fields.append((data[off : off + 11].split(b"\0")[0].decode(), data[off + 16]))
        off += 32
    rows = []
    for i in range(n):
        rec = data[header_len + i * rec_len : header_len + (i + 1) * rec_len]
        pos, row = 1, {}
        for name, length in fields:
            row[name] = rec[pos : pos + length].decode("latin1").strip()
            pos += length
        rows.append(row)
    return rows


def read_shp_polygons(data: bytes) -> list[list[list[list[float]]] | None]:
    """Polygon records (type 5) of a .shp: a list of rings per record, [lon, lat] pairs."""
    out: list[list[list[list[float]]] | None] = []
    pos = 100
    while pos + 8 <= len(data):
        (length_words,) = struct.unpack(">i", data[pos + 4 : pos + 8])
        rec = data[pos + 8 : pos + 8 + length_words * 2]
        pos += 8 + length_words * 2
        (stype,) = struct.unpack("<i", rec[:4])
        if stype != 5:
            out.append(None)
            continue
        nparts, npoints = struct.unpack("<ii", rec[36:44])
        parts = list(struct.unpack(f"<{nparts}i", rec[44 : 44 + 4 * nparts]))
        base = 44 + 4 * nparts
        pts = [
            [round(x, 4), round(y, 4)]
            for x, y in struct.iter_unpack("<dd", rec[base : base + 16 * npoints])
        ]
        bounds = [*parts, npoints]
        out.append([pts[bounds[k] : bounds[k + 1]] for k in range(nparts)])
    return out


_TS_RE = re.compile(r"\b(?:DVLPG\s+)?(?:AREA|LINE|ISOL)?\s*TS(?:RA)?\b")
_TOP_RE = re.compile(r"TOPS?\s+(?:EST\s+)?(?:TO\s+|ABV\s+)?FL(\d{3})")


def load_cwas(path: Path) -> list[dict[str, Any]]:
    """CWA features over the corridor bbox, in the aviationweather.gov CWA GeoJSON shape.

    Property names of the live CWA feed could not be verified (none were active when we
    looked); we use `cwsu, seriesId, hazard, issueTime, validTimeFrom/To, rawCWA`.
    """
    with zipfile.ZipFile(path) as z:
        names = {Path(n).suffix: n for n in z.namelist()}
        rows = read_dbf(z.read(names[".dbf"]))
        polys = read_shp_polygons(z.read(names[".shp"]))
    feats: list[dict[str, Any]] = []
    for row, rings in zip(rows, polys, strict=True):
        if not rings or not _TS_RE.search(row["NARRATIV"]):
            continue
        xs = [p[0] for ring in rings for p in ring]
        ys = [p[1] for ring in rings for p in ring]
        if max(xs) < BBOX[1] or min(xs) > BBOX[3] or max(ys) < BBOX[0] or min(ys) > BBOX[2]:
            continue
        top = _TOP_RE.search(row["NARRATIV"])
        props: dict[str, Any] = {
            "cwsu": row["CENTER"],
            "seriesId": row["NUMBER"],
            "hazard": "TS",
            "issueTime": row["ISSUE"].replace("Z", ".000Z"),
            "validTimeFrom": row["ISSUE"].replace("Z", ".000Z"),
            "validTimeTo": row["EXPIRE"].replace("Z", ".000Z"),
            "top": int(top.group(1)) if top else None,
            "rawCWA": f"{row['CENTER']} CWA {row['NUMBER']} {row['NARRATIV']}",
            "prodId": row["PROD_ID"],
        }
        feats.append({"type": "Feature", "properties": props,
                      "geometry": {"type": "Polygon", "coordinates": rings}})  # fmt: skip
    feats.sort(key=lambda f: (f["properties"]["issueTime"], f["properties"]["prodId"]))
    return feats


def cwa_snapshot(feats: list[dict[str, Any]], t: datetime) -> dict[str, Any]:
    keep = [
        f for f in feats
        if parse_iso(f["properties"]["issueTime"]) <= t < parse_iso(f["properties"]["validTimeTo"])
    ]  # fmt: skip
    return {"type": "FeatureCollection", "features": keep}


# ---------------------------------------------------------------------------------- traffic
FT_M = 0.3048
KT_MS = 0.514444
FPM_MS = 0.00508
_HEX6 = re.compile(r"^[0-9a-f]{6}$")
_MEMBER = re.compile(r"^(?:\./)?traces/[0-9a-f]{2}/trace_full_([0-9a-f]{6})\.json$")
MAX_MEMBER_BYTES = 64 * 1024 * 1024  # a corrupt/hostile member cannot blow up memory


def parse_trace(args: tuple[str, bytes, float, float]) -> dict[str, Any] | None:
    """One trace member -> its points inside BBOX (and the window), else None. Pure."""
    name, blob, w_start, w_end = args
    m = _MEMBER.match(name)
    if m is None:
        return None
    try:
        d = zlib.decompressobj(31)
        raw = d.decompress(blob, MAX_MEMBER_BYTES)
        if d.unconsumed_tail:
            return None  # larger than the cap: skip
        doc = json.loads(raw)
    except (zlib.error, ValueError):
        return None
    if not isinstance(doc, dict) or not isinstance(doc.get("trace"), list):
        return None
    t0 = doc.get("timestamp")
    if not isinstance(t0, int | float):
        return None
    flight: str | None = None
    squawk: str | None = None
    pts: list[list[Any]] = []
    for row in doc["trace"]:
        try:
            dt, lat, lon, alt, gs, trk = row[0], row[1], row[2], row[3], row[4], row[5]
            det = row[8] if len(row) > 8 else None
            if isinstance(det, dict):
                if isinstance(det.get("flight"), str) and det["flight"].strip():
                    flight = det["flight"].strip()
                if isinstance(det.get("squawk"), str):
                    squawk = det["squawk"]
            t = t0 + dt
            if not (w_start <= t <= w_end and in_bbox(lat, lon)):
                continue
            vr = row[7] if len(row) > 7 else None
            pts.append(
                [round(t, 1), round(lat, 6), round(lon, 6), alt, gs, trk, vr, flight, squawk]
            )
        except (TypeError, IndexError):
            continue
    if not pts:
        return None
    return {"icao": m.group(1), "pts": pts}


def stream_tar(parts: list[Path]) -> Iterator[tuple[str, bytes]]:
    """Members of a split tar (parts concatenated on the fly), read in memory only."""

    class Chain(io.RawIOBase):
        def __init__(self) -> None:
            self.files = [p.open("rb") for p in parts]
            self.i = 0

        def readable(self) -> bool:
            return True

        def readinto(self, b: Any) -> int:
            while self.i < len(self.files):
                n = self.files[self.i].readinto(b)
                if n:
                    return n
                self.i += 1
            return 0

    with tarfile.open(fileobj=io.BufferedReader(Chain(), 1 << 20), mode="r|") as tf:
        for member in tf:
            if not member.isfile() or _MEMBER.match(member.name) is None:
                continue
            f = tf.extractfile(member)
            if f is not None and member.size <= MAX_MEMBER_BYTES:
                yield member.name, f.read()


def _flush(
    pool: Any, batch: list[tuple[str, bytes, float, float]], merged: dict[str, list[list[Any]]]
) -> int:
    kept = 0
    for res in pool.map(parse_trace, batch, chunksize=8):
        if res is not None:
            merged.setdefault(res["icao"], []).extend(res["pts"])
            kept += 1
    batch.clear()
    return kept


def extract_traffic(adsb_dir: Path, out: Path, releases: list[str]) -> None:
    w_start = (START - timedelta(seconds=60)).timestamp()
    w_end = END.timestamp()
    merged: dict[str, list[list[Any]]] = {}
    for release in releases:
        parts = sorted(adsb_dir.glob(f"{release}.tar.a?"))
        if not parts:
            print(f"no tar parts for {release} in {adsb_dir}; skipped", file=sys.stderr)
            continue
        print(f"reading {release}: {[p.name for p in parts]}")
        seen = kept = 0
        batch: list[tuple[str, bytes, float, float]] = []
        size = 0
        with multiprocessing.Pool() as pool:
            for name, blob in stream_tar(parts):
                seen += 1
                batch.append((name, blob, w_start, w_end))
                size += len(blob)
                if size >= 48 * 1024 * 1024:
                    kept += _flush(pool, batch, merged)
                    size = 0
                    print(f"  {seen} traces, {kept} in bbox", flush=True)
            kept += _flush(pool, batch, merged)
        print(f"  done: {seen} traces, {kept} with points in the corridor")
    aircraft = {}
    for icao in sorted(merged):
        pts = sorted(merged[icao], key=lambda p: p[0])
        aircraft[icao] = pts
    doc = {
        "source": f"adsb.lol globe_history {', '.join(releases)} ({ATTRIBUTION})",
        "bbox": list(BBOX),
        "columns": [
            "t",
            "lat",
            "lon",
            "alt_baro_ft|ground",
            "gs_kt",
            "track",
            "baro_rate_fpm",
            "flight",
            "squawk",
        ],  # fmt: skip
        "aircraft": aircraft,
    }
    write_gz(out, dump(doc).encode())
    print(f"wrote {out} ({out.stat().st_size / 1e6:.1f} MB, {len(aircraft)} aircraft)")


def write_gz(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(gzip.compress(data, mtime=0))


def load_tracks(path: Path) -> dict[str, list[list[Any]]]:
    with gzip.open(path, "rb") as f:
        doc = json.loads(f.read())
    return {k: v for k, v in doc["aircraft"].items() if _HEX6.match(k)}


def state_vector(icao: str, p: list[Any]) -> list[Any]:
    t, lat, lon, alt, gs, trk, vr, flight, squawk = p
    ground = alt == "ground"
    baro = None if ground or not isinstance(alt, int | float) else round(alt * FT_M, 2)
    return [
        icao,
        f"{flight:<8}" if flight else None,
        "Unknown",  # adsb.lol has no origin country
        int(t),
        int(t),
        lon,
        lat,
        baro,
        ground,
        round(gs * KT_MS, 2) if isinstance(gs, int | float) else None,
        round(trk, 2) if isinstance(trk, int | float) else None,
        round(vr * FPM_MS, 2) if isinstance(vr, int | float) else None,
        None,
        None,
        squawk,
        False,
        0,
    ]


def traffic_snapshots(
    tracks: dict[str, list[list[Any]]], start: datetime, end: datetime
) -> Iterator[tuple[datetime, dict[str, Any]]]:
    times = {icao: [p[0] for p in pts] for icao, pts in tracks.items()}
    for t in frange(start, end, TRAFFIC_STEP):
        ts = t.timestamp()
        states = []
        for icao in sorted(tracks):
            i = bisect.bisect_right(times[icao], ts) - 1  # latest point at or before t
            if i >= 0 and ts - times[icao][i] <= TRAFFIC_MAX_POINT_AGE:
                states.append(state_vector(icao, tracks[icao][i]))
        if states:  # an empty snapshot would be a "no traffic" lie: leave a gap instead
            yield t, {"time": int(ts), "states": states}


# ---------------------------------------------------------------------------------- building
def write_snapshot(out: Path, raw: RawFetch) -> None:
    path = out / key_for(raw.feed, raw.fetched_at)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(encode(raw))


def ok_fetch(feed: Any, url: str, t: datetime, payload: Any) -> RawFetch:
    return RawFetch(
        feed=feed, url=url, fetched_at=t, ok=True, http_status=200,
        payload=dump(payload), content_type="application/json",
    )  # fmt: skip


def build(out: Path, src: Path, tracks_path: Path | None) -> dict[str, int]:
    counts: dict[str, int] = {}
    metars, rejects = load_metars(DEMO / "metar.csv")
    tafs = load_tafs(src)
    pireps = load_pireps(src / "pirep.csv")
    cwas = load_cwas(src / "cwa.zip")
    metar_url = "archive:iem/asos?stations=9&day=2026-06-18#reconstructed from demo-day/metar.csv"
    taf_url = "archive:iem/afos?pil=TAF{ICAO}#reconstructed from raw TAF text"
    pirep_url = "archive:iem/gis/pireps.py?day=2026-06-18#reconstructed"
    cwa_url = "archive:iem/gis/cwas.py?day=2026-06-18#reconstructed"
    for t in frange(START, END, WEATHER_STEP):
        m = metar_snapshot(metars, t)
        if m:  # before the first archived report there is nothing to replay
            write_snapshot(out, ok_fetch("metar", metar_url, t, m))
            counts["metar"] = counts.get("metar", 0) + 1
        tf = taf_snapshot(tafs, t)
        if tf:
            write_snapshot(out, ok_fetch("taf", taf_url, t, tf))
            counts["taf"] = counts.get("taf", 0) + 1
        write_snapshot(out, ok_fetch("pirep", pirep_url, t, pirep_snapshot(pireps, t)))
        write_snapshot(out, ok_fetch("cwa", cwa_url, t, cwa_snapshot(cwas, t)))
        write_snapshot(out, failed("gairmet", "archive:none/gairmet", t, GAIRMET_ERROR))
        for feed in ("pirep", "cwa", "gairmet"):
            counts[feed] = counts.get(feed, 0) + 1
    if tracks_path is not None:
        tracks = load_tracks(tracks_path)
        url = f"archive:adsb.lol/globe_history/{ADSB_RELEASE}#reconstructed {ATTRIBUTION}"
        for t, payload in traffic_snapshots(tracks, START, END):
            write_snapshot(out, ok_fetch("traffic", url, t, payload))
            counts["traffic"] = counts.get("traffic", 0) + 1
    counts["metar_rejected"] = len(rejects)
    for r in rejects:
        print("METAR rejected:", r, file=sys.stderr)
    return counts


# ---------------------------------------------------------------------------------- network
def http_get(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})  # noqa: S310
    with urllib.request.urlopen(req, timeout=120) as r:  # noqa: S310 - fixed https hosts
        data: bytes = r.read()
    time.sleep(1.2)  # IEM: at most 1 request per second
    return data


def download(url: str, dest: Path) -> None:
    """Stream a large file to disk (never into memory); a partial file is removed."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})  # noqa: S310
    tmp = dest.with_name(dest.name + ".part")
    try:
        with urllib.request.urlopen(req, timeout=120) as r, tmp.open("wb") as f:  # noqa: S310
            while chunk := r.read(1 << 20):
                f.write(chunk)
        tmp.replace(dest)
    finally:
        tmp.unlink(missing_ok=True)


def fetch_sources(src: Path) -> None:
    src.mkdir(parents=True, exist_ok=True)
    for icao in TAF_STATIONS:
        path = src / f"taf_{icao}.txt"
        if path.exists():
            continue
        q = urllib.parse.urlencode({
            "pil": f"TAF{icao[1:]}", "sdate": "2026-06-17T06:00Z", "edate": "2026-06-19T05:00Z",
            "fmt": "text", "order": "asc", "limit": 500,
        })  # fmt: skip
        path.write_bytes(http_get(f"{IEM}/cgi-bin/afos/retrieve.py?{q}"))
        print("fetched", path.name)
    path = src / "pirep.csv"
    if not path.exists():
        q = urllib.parse.urlencode(
            {"sts": "2026-06-18T10:00Z", "ets": "2026-06-19T04:00Z", "fmt": "csv"}
        )
        text = http_get(f"{IEM}/cgi-bin/request/gis/pireps.py?{q}").decode()
        rows = list(csv.DictReader(io.StringIO(text)))
        keep = [r for r in rows if _inside(r)]  # the endpoint ignores lat/lon: clip here
        with path.open("w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0].keys()), lineterminator="\n")
            w.writeheader()
            w.writerows(keep)
        print(f"fetched pirep.csv ({len(keep)} of {len(rows)} rows in the corridor box)")
    path = src / "cwa.zip"
    if not path.exists():
        q = urllib.parse.urlencode({
            "year1": 2026, "month1": 6, "day1": 18, "hour1": 0, "minute1": 0,
            "year2": 2026, "month2": 6, "day2": 19, "hour2": 6, "minute2": 0, "format": "csv",
        })  # fmt: skip
        path.write_bytes(http_get(f"{IEM}/cgi-bin/request/gis/cwas.py?{q}"))
        print("fetched cwa.zip")


def _inside(row: dict[str, str]) -> bool:
    try:
        return in_bbox(float(row["LAT"]), float(row["LON"]))
    except ValueError:
        return False


def fetch_adsb(adsb_dir: Path, releases: list[str]) -> None:
    adsb_dir.mkdir(parents=True, exist_ok=True)
    host = "github.com"
    for release in releases:
        for suffix in ("aa", "ab", "ac"):
            url = f"https://{host}/{ADSB_REPO}/releases/download/{release}/{release}.tar.{suffix}"
            dest = adsb_dir / f"{release}.tar.{suffix}"
            if dest.exists():
                continue
            try:
                download(url, dest)
            except urllib.error.HTTPError as exc:
                if exc.code == 404:
                    break  # no more parts
                raise
            print("downloaded", dest.name)


# ---------------------------------------------------------------------------------- stats
def haversine_nm(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = (
        math.sin((p2 - p1) / 2) ** 2
        + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    )
    return 2 * 3440.065 * math.asin(math.sqrt(a))


def stats(tracks_path: Path) -> None:
    tracks = load_tracks(tracks_path)
    w0, w1 = (
        datetime(2026, 6, 18, 17, tzinfo=UTC).timestamp(),
        datetime(2026, 6, 19, 0, tzinfo=UTC).timestamp(),
    )
    in_win = {k for k, pts in tracks.items() if any(w0 <= p[0] < w1 for p in pts)}
    low = set()
    near: set[str] = set()
    for k in in_win:
        for p in tracks[k]:
            if w0 <= p[0] < w1 and isinstance(p[3], int | float) and p[3] < 5000:
                low.add(k)
                if haversine_nm(p[1], p[2], STX[1], STX[0]) <= 10:
                    near.add(k)
    print(f"aircraft with points in the corridor box, any time in file: {len(tracks)}")
    print(f"aircraft in box 17Z-24Z: {len(in_win)}")
    print(f"  airborne below 5,000 ft at some point 17Z-24Z: {len(low)}")
    print(f"  ... within 10 NM of the STX entry point, below 5,000 ft: {len(near)}")
    peak = 0
    for t in frange(
        datetime(2026, 6, 18, 17, tzinfo=UTC),
        datetime(2026, 6, 18, 23, 59, tzinfo=UTC),
        timedelta(minutes=1),
    ):
        n = sum(1 for _ in [1] for k in near if _alive(tracks[k], t.timestamp()))
        peak = max(peak, n)
    print(f"  peak simultaneous (point <=30 s old) near STX below 5,000 ft: {peak}")


def _alive(pts: list[list[Any]], ts: float) -> bool:
    i = bisect.bisect_right([p[0] for p in pts], ts) - 1
    if i < 0 or ts - pts[i][0] > TRAFFIC_MAX_POINT_AGE:
        return False
    p = pts[i]
    return (
        isinstance(p[3], int | float)
        and p[3] < 5000
        and haversine_nm(p[1], p[2], STX[1], STX[0]) <= 10
    )


def main(argv: Iterable[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("fetch")
    for name in ("fetch-adsb", "extract-traffic"):
        p = sub.add_parser(name)
        p.add_argument("--adsb-dir", type=Path, required=True)
        p.add_argument(
            "--next-day", action="store_true", help="also use the 06-19 release (00Z-04Z)"
        )
        if name == "extract-traffic":
            p.add_argument("--tracks", type=Path, required=True)
    b = sub.add_parser("build")
    b.add_argument("--out", type=Path, default=DEFAULT_OUT)
    b.add_argument("--tracks", type=Path, default=None)
    s = sub.add_parser("stats")
    s.add_argument("--tracks", type=Path, required=True)
    args = ap.parse_args(list(argv) if argv is not None else None)
    if args.cmd == "fetch":
        fetch_sources(SOURCES)
    elif args.cmd == "fetch-adsb":
        fetch_adsb(args.adsb_dir, [ADSB_RELEASE] + ([ADSB_NEXT_RELEASE] if args.next_day else []))
    elif args.cmd == "extract-traffic":
        extract_traffic(
            args.adsb_dir,
            args.tracks,
            [ADSB_RELEASE] + ([ADSB_NEXT_RELEASE] if args.next_day else []),
        )
    elif args.cmd == "build":
        print(build(args.out, SOURCES, args.tracks))
    else:
        stats(args.tracks)
    return 0


if __name__ == "__main__":
    sys.exit(main())
