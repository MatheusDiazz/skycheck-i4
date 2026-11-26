"""Recorder: layout, failure recording, scheduling, budget limits, CLI. No network."""

from __future__ import annotations

import gzip
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
import respx

from skycheck.clock import FixedClock
from skycheck.config import REPO_ROOT
from skycheck.ingest import recorder
from skycheck.ingest.opensky import STATES_URL
from skycheck.ingest.sources import LiveSource, ReplaySource
from skycheck.ingest.storage import LocalStorage, open_storage, parse_key

AT = datetime(2026, 11, 26, 8, 0, 5, tzinfo=UTC)
AW = "https://aviationweather.gov/api/data/"
FIX = REPO_ROOT / "data" / "fixtures" / "recordings"


def fixture_body(feed: str) -> str:
    # reuse the recorded payloads as the "network" so the test data stays real
    res = ReplaySource(FIX)
    key = res.latest_before(feed, datetime(2026, 11, 26, 9, tzinfo=UTC))  # type: ignore[arg-type]
    assert key
    return json.loads(gzip.decompress(res.storage.read(key[1])))["payload"]  # type: ignore[no-any-return]


class Ticker:
    """Fake sleep that advances the FixedClock, so scheduling is testable instantly."""

    def __init__(self, clock: FixedClock) -> None:
        self.clock = clock
        self.sleeps: list[float] = []

    def __call__(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.clock.advance(seconds=seconds)


def mock_all() -> dict[str, respx.Route]:
    routes = {
        f: respx.get(AW + f).mock(return_value=httpx.Response(200, text=fixture_body(f)))
        for f in ("metar", "taf", "pirep", "cwa", "gairmet")
    }
    routes["traffic"] = respx.get(STATES_URL).mock(
        return_value=httpx.Response(200, text=fixture_body("traffic"))
    )
    return routes


@respx.mock
def test_once_writes_every_feed_in_the_replay_layout(tmp_path: Path) -> None:
    mock_all()
    clock = FixedClock(AT)
    out = recorder.run(LiveSource(clock), LocalStorage(tmp_path), clock, once=True)
    assert [o.feed for o in out] == ["metar", "taf", "pirep", "cwa", "gairmet", "traffic"]
    assert all(o.ok and o.where for o in out)
    files = sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*") if p.is_file())
    assert files == [
        "2026-11-26/cwa/080005Z.json.gz",
        "2026-11-26/gairmet/080005Z.json.gz",
        "2026-11-26/metar/080005Z.json.gz",
        "2026-11-26/pirep/080005Z.json.gz",
        "2026-11-26/taf/080005Z.json.gz",
        "2026-11-26/traffic/080005Z.json.gz",
    ]
    doc = json.loads(gzip.decompress((tmp_path / files[2]).read_bytes()))
    assert doc["ok"] is True and doc["http_status"] == 200 and doc["error"] is None
    assert doc["fetched_at"] == "2026-11-26T08:00:05+00:00"
    assert doc["payload"] == fixture_body("metar")  # raw payload byte-for-byte
    # and the replay source reads what the recorder wrote
    replay = ReplaySource(tmp_path)
    for feed in ("metar", "taf", "pirep", "cwa", "gairmet", "traffic"):
        assert replay.fetch(feed, AT + timedelta(minutes=1)).ok, feed  # type: ignore[arg-type]


@respx.mock
def test_a_feed_error_is_recorded_and_the_others_continue(tmp_path: Path) -> None:
    routes = mock_all()
    routes["taf"].mock(return_value=httpx.Response(503, text="down"))
    routes["traffic"].mock(side_effect=httpx.ConnectError("boom"))
    clock = FixedClock(AT)
    out = recorder.run(LiveSource(clock), LocalStorage(tmp_path), clock, once=True)
    by = {o.feed: o for o in out}
    assert by["metar"].ok and by["gairmet"].ok
    assert not by["taf"].ok and not by["traffic"].ok
    assert by["taf"].where and by["traffic"].where  # failures are written too
    replay = ReplaySource(tmp_path)
    taf = replay.fetch("taf", AT)
    assert not taf.ok and "503" in (taf.error or "")
    assert not replay.fetch("traffic", AT).ok


@respx.mock
def test_unexpected_exception_does_not_kill_the_recorder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock_all()
    clock = FixedClock(AT)
    src = LiveSource(clock)

    def explode(feed: str) -> None:
        raise RuntimeError("bug")

    monkeypatch.setattr(src.weather, "fetch", explode)
    out = recorder.run(src, LocalStorage(tmp_path), clock, once=True)
    assert len(out) == 6 and out[-1].ok  # traffic still recorded
    assert not ReplaySource(tmp_path).fetch("metar", AT).ok


@respx.mock
def test_a_failing_storage_write_does_not_kill_the_recorder() -> None:
    mock_all()

    class Broken:
        def write(self, key: str, data: bytes) -> str:
            raise OSError("disk full")

        def read(self, key: str) -> bytes:
            raise OSError

        def list(self, prefix: str) -> list[str]:
            return []

    clock = FixedClock(AT)
    out = recorder.run(LiveSource(clock), Broken(), clock, once=True)
    assert len(out) == 6 and all(o.where is None for o in out)


@respx.mock
def test_duration_schedule_traffic_every_interval_weather_every_300s(tmp_path: Path) -> None:
    routes = mock_all()
    clock = FixedClock(AT)
    tick = Ticker(clock)
    src = LiveSource(clock, opensky_client_id="i", opensky_client_secret="s")
    respx.post(url__startswith="https://auth.opensky-network.org").mock(
        return_value=httpx.Response(200, json={"access_token": "T", "expires_in": 1800})
    )
    recorder.run(src, LocalStorage(tmp_path), clock, duration=600, sleep=tick)
    # Cloud Run job shape: 600 s at 60 s -> 10 traffic polls, weather at t=0 and t=300
    assert routes["traffic"].call_count == 10
    assert routes["metar"].call_count == 2
    assert routes["gairmet"].call_count == 2
    assert all(abs(s - 60) < 1e-6 or abs(s) < 1e-6 for s in tick.sleeps)


@respx.mock
def test_anonymous_opensky_interval_is_raised_to_fit_the_credit_budget(tmp_path: Path) -> None:
    routes = mock_all()
    clock = FixedClock(AT)
    recorder.run(
        LiveSource(clock), LocalStorage(tmp_path), clock, duration=600, sleep=Ticker(clock)
    )
    # 400 credits/day -> at most one poll per 216 s: t=0, 216, 432
    assert routes["traffic"].call_count == 3


@respx.mock
def test_weather_stays_far_below_100_requests_per_minute(tmp_path: Path) -> None:
    routes = mock_all()
    clock = FixedClock(AT)
    recorder.run(
        LiveSource(clock),
        LocalStorage(tmp_path),
        clock,
        duration=3600,
        weather_interval=300,
        sleep=Ticker(clock),
    )
    per_hour = sum(routes[f].call_count for f in ("metar", "taf", "pirep", "cwa", "gairmet"))
    assert per_hour == 5 * 12


def test_keys_roundtrip() -> None:
    assert parse_key("2026-11-26/metar/080005Z.json.gz") == (
        "2026-11-26",
        "metar",
        AT.replace(second=5),
    )
    assert parse_key("2026-11-26/bogus/080005Z.json.gz") is None
    assert parse_key("2026-11-26/metar/readme.txt") is None


def test_storage_selects_backend() -> None:
    assert isinstance(open_storage("/tmp/x"), LocalStorage)  # noqa: S108


@respx.mock
def test_cli_exact_flags_and_once_run(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    mock_all()
    code = recorder.main(
        ["--once", "--traffic-interval", "60", "--weather-interval", "300", "--out", str(tmp_path)]
    )
    assert code == 0
    days = list(tmp_path.iterdir())
    assert len(days) == 1 and len(list(days[0].iterdir())) == 6


@respx.mock
def test_cli_exit_code_is_nonzero_when_every_feed_failed(tmp_path: Path) -> None:
    respx.route().mock(return_value=httpx.Response(500))
    assert recorder.main(["--once", "--out", str(tmp_path)]) == 1
    assert len(list(tmp_path.rglob("*.json.gz"))) == 6  # the outage itself is on record


def test_cli_rejects_unknown_flags() -> None:
    with pytest.raises(SystemExit):
        recorder.main(["--bogus"])


@respx.mock
def test_exit_code_is_nonzero_and_logged_at_error_when_one_feed_never_succeeded(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    routes = mock_all()
    routes["taf"].mock(return_value=httpx.Response(503, text="down"))
    with caplog.at_level("ERROR", logger="skycheck.recorder"):
        code = recorder.main(["--once", "--out", str(tmp_path)])
    assert code == 1
    errors = [r for r in caplog.records if r.levelname == "ERROR"]
    assert errors and "taf" in errors[-1].getMessage()


def test_exit_code_is_zero_when_every_feed_succeeded_at_least_once() -> None:
    ok = [recorder.Outcome(f, True, "x") for f in recorder.RECORDED_FEEDS]
    bad = [recorder.Outcome("taf", False, "y")]
    assert recorder.exit_code([*ok, *bad]) == 0  # a later failure does not fail the run
    assert recorder.exit_code([o for o in ok if o.feed != "traffic"]) == 1
