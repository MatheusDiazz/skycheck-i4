"""The committed demo-day replay pack (18 June 2026) and the script that builds it. No network."""

from __future__ import annotations

import gzip
import importlib.util
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from skycheck.ingest.obs import obs_from_record
from skycheck.ingest.raw import RawFetch
from skycheck.ingest.sources import ReplaySource
from skycheck.ingest.storage import decode

REPO = Path(__file__).resolve().parents[3]
PACK = REPO / "data" / "fixtures" / "demo-day" / "recordings"
DAY = PACK / "2026-06-18"


def _load_script() -> ModuleType:
    path = REPO / "scripts" / "build_demo_day.py"
    spec = importlib.util.spec_from_file_location("build_demo_day", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["build_demo_day"] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def bdd() -> ModuleType:
    return _load_script()


def at(h: int, m: int = 0, day: int = 18) -> datetime:
    return datetime(2026, 6, day, h, m, tzinfo=UTC)


def snapshots(feed: str) -> list[tuple[datetime, RawFetch]]:
    out = []
    for p in sorted(PACK.glob(f"*/{feed}/*.json.gz")):
        raw = decode(p.read_bytes())
        out.append((raw.fetched_at, raw))
    return sorted(out, key=lambda x: x[0])


# ------------------------------------------------------------------ the committed pack
def test_replay_at_storm_shows_klal_thunderstorm() -> None:
    src = ReplaySource(PACK)
    res = src.fetch("metar", at(18, 30))
    assert res.ok
    klal = [r for r in res.records if r.ref.startswith("metar:KLAL:")]
    newest = max(klal, key=lambda r: r.observed_at)
    obs = obs_from_record("KLAL", newest)
    assert obs.observed_at == at(18, 30)
    assert obs.visibility_mi == 2.0
    assert "+TSRA" in obs.present_weather
    assert obs.raw_text and obs.raw_text.startswith("KLAL 181830Z 27035G49KT 2SM +TSRA")
    assert res.missing_stations == ()  # all 9 stations reported in the 2 h before


@pytest.mark.parametrize("feed", ["metar", "taf", "pirep", "cwa", "traffic"])
def test_every_feed_replays_across_the_demo_window(feed: str) -> None:
    src = ReplaySource(PACK)
    for hour, minute in [(17, 0), (18, 30), (20, 0), (23, 55)]:
        res = src.fetch(feed, at(hour, minute))  # type: ignore[arg-type]
        assert res.ok, f"{feed} at {hour}:{minute}: {res.error}"
        if feed in ("metar", "taf", "traffic"):
            assert res.records  # never an empty success for these feeds


def test_replay_runs_past_midnight_into_the_next_utc_day() -> None:
    src = ReplaySource(PACK)
    res = src.fetch("metar", at(3, 30, day=19))
    assert res.ok
    assert (src.latest_before("metar", at(3, 59, day=19)) or (None,))[0] >= at(3, 55, day=19)


def test_gairmet_is_an_explicit_failure_not_empty() -> None:
    src = ReplaySource(PACK)
    res = src.fetch("gairmet", at(18, 30))
    assert not res.ok
    assert res.error is not None and "not archived" in res.error
    assert res.records == []


def test_taf_stations_without_a_taf_are_reported_missing() -> None:
    res = ReplaySource(PACK).fetch("taf", at(18, 30))
    assert res.ok
    assert set(res.missing_stations) == {"KORL", "KGIF", "KBOW"}


def test_every_snapshot_is_marked_as_a_reconstructed_archive() -> None:
    for feed in ("metar", "taf", "pirep", "cwa", "gairmet", "traffic"):
        snaps = snapshots(feed)
        assert snaps, feed
        assert all(raw.url.startswith("archive:") for _, raw in snaps)


def test_traffic_carries_the_adsblol_attribution() -> None:
    for _, raw in snapshots("traffic"):
        assert "© adsb.lol contributors, ODbL" in raw.url


def _observed_times(feed: str, raw: RawFetch) -> list[datetime]:
    assert raw.payload is not None
    data = json.loads(raw.payload)
    if feed == "metar":
        return [datetime.fromtimestamp(m["obsTime"], UTC) for m in data]
    if feed == "taf":
        return [datetime.fromisoformat(t["issueTime"].replace("Z", "+00:00")) for t in data]
    if feed in ("pirep", "cwa"):
        key = "obsTime" if feed == "pirep" else "issueTime"
        return [
            datetime.fromisoformat(f["properties"][key].replace("Z", "+00:00"))
            for f in data["features"]
        ]
    return [datetime.fromtimestamp(s[4], UTC) for s in data["states"]]


@pytest.mark.parametrize("feed", ["metar", "taf", "pirep", "cwa", "traffic"])
def test_no_snapshot_contains_a_record_from_its_future(feed: str) -> None:
    for t, raw in snapshots(feed):
        assert all(o <= t for o in _observed_times(feed, raw)), f"{feed} {t}"


def test_pirep_and_metar_lookback_limits() -> None:
    for t, raw in snapshots("pirep"):
        assert all(t - o <= timedelta(minutes=90) for o in _observed_times("pirep", raw))
    for t, raw in snapshots("metar"):
        assert all(t - o < timedelta(hours=2) for o in _observed_times("metar", raw))


def test_cwa_and_taf_are_still_valid_at_snapshot_time() -> None:
    for t, raw in snapshots("cwa"):
        assert raw.payload
        for f in json.loads(raw.payload)["features"]:
            end = datetime.fromisoformat(f["properties"]["validTimeTo"].replace("Z", "+00:00"))
            assert t < end
    for t, raw in snapshots("taf"):
        assert raw.payload
        assert all(x["validTimeTo"] > t.timestamp() for x in json.loads(raw.payload))


def test_traffic_snapshots_are_every_60s_and_opensky_shaped() -> None:
    snaps = snapshots("traffic")
    times = [t for t, _ in snaps]
    assert times[0] <= at(17, 0) and times[-1] >= at(23, 59)
    gaps = {(b - a).total_seconds() for a, b in zip(times, times[1:], strict=False)}
    assert 60.0 in gaps
    raw = dict(snaps)[at(20, 0)]
    assert raw.payload
    states = json.loads(raw.payload)["states"]
    assert states and all(len(s) == 17 and len(s[0]) == 6 for s in states)
    assert all(s[7] is None or -300 <= s[7] < 20000 for s in states)  # baro altitude in metres


def test_pack_is_small_enough_to_commit() -> None:
    total = sum(p.stat().st_size for p in PACK.rglob("*") if p.is_file())
    assert total < 30_000_000


# ------------------------------------------------------------------ the build script
def _tree(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(root.rglob("*.gz"))}


def _tiny_tracks(tmp: Path) -> Path:
    pts = [[at(18, 0).timestamp() + 20 * i, 28.0, -81.8, 1500, 120.0, 90.0, 0, "SIM001", "1200"]
           for i in range(30)]  # fmt: skip
    doc = {"aircraft": {"abc123": pts, "~bad": pts}}
    path = tmp / "tracks.json.gz"
    path.write_bytes(gzip.compress(json.dumps(doc).encode(), mtime=0))
    return path


def test_build_is_deterministic_and_matches_the_committed_weather(
    bdd: ModuleType, tmp_path: Path
) -> None:
    tracks = _tiny_tracks(tmp_path)
    a, b = tmp_path / "a", tmp_path / "b"
    bdd.build(a, bdd.SOURCES, tracks)
    bdd.build(b, bdd.SOURCES, tracks)
    assert _tree(a) == _tree(b)
    committed = _tree(PACK)
    rebuilt = _tree(a)
    for key, data in rebuilt.items():
        if "/traffic/" not in key:
            assert committed[key] == data, key
    assert all(
        k.startswith("2026-06-18/traffic/18") or "/traffic/" not in k for k in rebuilt
    )  # the tiny track only exists around 18:00


def test_traffic_snapshot_never_uses_a_future_point_or_a_stale_one(bdd: ModuleType) -> None:
    base = at(18, 0).timestamp()
    pts = [
        [base + 10, 28.0, -81.8, 1500, 100.0, 90.0, 0, None, None],
        [base + 100, 28.0, -81.7, "ground", 0.0, 90.0, None, None, None],
    ]
    snaps = dict(bdd.traffic_snapshots({"abc123": pts}, at(18, 0), at(18, 3)))
    assert at(18, 0) not in snaps  # the only point is 10 s in the future
    assert at(18, 1) not in snaps  # last point is 50 s old: a gap, not stale data
    assert at(18, 2) in snaps  # point at +100 s is 20 s old
    last = snaps[at(18, 2)]["states"][0]
    assert last[5] == -81.7 and last[3] == int(base + 100)
    assert last[8] is True and last[7] is None  # on the ground: no altitude
    assert at(18, 3) not in snaps  # 80 s old again


def test_metar_conversion_keeps_missing_fields_missing(bdd: ModuleType) -> None:
    valid = at(19, 35)
    bad = bdd.metar_object(
        "KBOW", valid, 27.94, -81.78, "KBOW 181935Z AUTO 13017KT TS 26/25 A2997 RMK AO2 PWINO"
    )
    assert bad["visib"] is None and bad["clouds"] == []
    assert bad["rawOb"].startswith("KBOW 181935Z")
    clr = bdd.metar_object(
        "KBOW", valid, 27.94, -81.78, "KBOW 181935Z AUTO 13017KT 10SM CLR 26/25 A2997"
    )
    assert clr["visib"] == "10+" and clr["clouds"] == [{"cover": "CLR", "base": None}]
    obs = bdd.metar_object(
        "KLAL", valid, 28.0, -82.0, "KLAL 181830Z 27035G49KT 2SM +TSRA OVC050 31/24 A3003"
    )
    assert obs["visib"] == 2 and obs["wxString"] == "+TSRA"
    assert obs["clouds"] == [{"cover": "OVC", "base": 5000}]
    assert obs["obsTime"] == int(at(18, 30).timestamp())


def test_taf_decoder_splits_change_groups(bdd: ModuleType) -> None:
    text = (
        "FTUS42 KMLB 181725\nTAFISM\nTAF\nKISM 181725Z 1818/1918 18009KT P6SM SCT035\n"
        "     FM181900 20008KT P6SM VCTS SCT045CB\n"
        "     TEMPO 1821/1824 VRB15G25KT 1 1/2SM TSRA BKN030CB=\n"
    )
    taf = bdd.decode_taf(text, at(18, 0))
    assert taf["icaoId"] == "KISM" and taf["issueTime"] == "2026-06-18T17:25:00.000Z"
    base, fm, tempo = taf["fcsts"]
    assert base["fcstChange"] is None and base["visib"] == "6+" and base["wdir"] == 180
    assert fm["fcstChange"] == "FM" and fm["wxString"] == "VCTS"
    assert tempo["fcstChange"] == "TEMPO" and tempo["visib"] == 1.5 and tempo["wgst"] == 25
    assert tempo["wdir"] is None  # VRB
    assert base["timeTo"] == fm["timeFrom"]


def test_cwa_in_force_only_between_issue_and_expiry(bdd: ModuleType) -> None:
    feats: list[dict[str, Any]] = bdd.load_cwas(bdd.SOURCES / "cwa.zip")
    assert feats and all(f["properties"]["hazard"] == "TS" for f in feats)
    assert bdd.cwa_snapshot(feats, at(16, 0))["features"] == []
    assert len(bdd.cwa_snapshot(feats, at(17, 0))["features"]) == 1  # ZMA 301, Tampa Bay area
    assert len(bdd.cwa_snapshot(feats, at(0, 30, day=19))["features"]) == 1
