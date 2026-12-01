"""LiveSource (mocked HTTP), ReplaySource (recorded fixtures), switches, backoff, OpenSky auth."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from skycheck.clock import FixedClock
from skycheck.config import REPO_ROOT
from skycheck.ingest.aviationweather import STATIONS
from skycheck.ingest.opensky import AUTH_URL, CREDIT_RESERVE, STATES_URL
from skycheck.ingest.raw import RawFetch, failed
from skycheck.ingest.source import Source
from skycheck.ingest.sources import LiveSource, ReplaySource
from skycheck.ingest.storage import LocalStorage, encode, key_for

FIX = REPO_ROOT / "data" / "fixtures" / "recordings"
AT = datetime(2026, 11, 26, 8, 0, tzinfo=UTC)
METAR_URL = "https://aviationweather.gov/api/data/metar"


def metars(*icaos: str, obs: int = 1795678500) -> str:
    return json.dumps([{"icaoId": i, "obsTime": obs, "rawOb": f"METAR {i} ..."} for i in icaos])


def live(clock: FixedClock | None = None, **kw: Any) -> LiveSource:
    return LiveSource(clock or FixedClock(AT), data_dir=REPO_ROOT / "data", **kw)


# --------------------------------------------------------------------------- protocol
def test_both_sources_satisfy_the_source_protocol() -> None:
    s1: Source = live()
    s2: Source = ReplaySource(FIX)
    assert s1 and s2


# --------------------------------------------------------------------------- replay
def test_replay_picks_latest_snapshot_at_or_before_at() -> None:
    src = ReplaySource(FIX)
    early = src.fetch("metar", datetime(2026, 11, 26, 7, 56, 10, tzinfo=UTC))
    late = src.fetch("metar", AT)
    assert early.ok and late.ok
    assert early.fetched_at < late.fetched_at
    assert early.fetched_at.strftime("%H%M%S") == "075606"
    assert late.fetched_at.strftime("%H%M%S") == "075632"


def test_replay_before_first_recording_fails_explicitly() -> None:
    res = ReplaySource(FIX).fetch("metar", datetime(2026, 11, 26, 7, 0, tzinfo=UTC))
    assert not res.ok and "no metar recording" in (res.error or "")


def test_replay_with_a_recording_gap_fails_instead_of_serving_old_data() -> None:
    res = ReplaySource(FIX).fetch("traffic", AT + timedelta(hours=2))
    assert not res.ok and "gap" in (res.error or "")


def test_replay_requires_aware_time() -> None:
    with pytest.raises(ValueError):
        ReplaySource(FIX).fetch("metar", datetime(2026, 11, 26, 8, 0))  # noqa: DTZ001


def test_replay_roundtrip_of_what_the_recorder_writes(tmp_path: Path) -> None:
    store = LocalStorage(tmp_path)
    payload = metars("KLAL", "KTPA")
    raw = RawFetch("metar", METAR_URL, AT, ok=True, http_status=200, payload=payload)
    where = store.write(key_for("metar", AT), encode(raw))
    assert Path(where).relative_to(tmp_path).as_posix() == "2026-11-26/metar/080000Z.json.gz"
    res = ReplaySource(tmp_path).fetch("metar", AT + timedelta(minutes=3))
    assert res.ok and res.fetched_at == AT
    assert [json.loads(r.payload)["icaoId"] for r in res.records] == ["KLAL", "KTPA"]
    assert json.loads(res.records[0].payload) == json.loads(payload)[0]


def test_replay_reads_the_day_before_across_midnight(tmp_path: Path) -> None:
    t = datetime(2026, 11, 25, 23, 58, tzinfo=UTC)
    raw = RawFetch("metar", METAR_URL, t, ok=True, payload=metars("KLAL"))
    LocalStorage(tmp_path).write(key_for("metar", t), encode(raw))
    res = ReplaySource(tmp_path).fetch("metar", datetime(2026, 11, 26, 0, 5, tzinfo=UTC))
    assert res.ok


def test_replay_reproduces_a_recorded_outage(tmp_path: Path) -> None:
    store = LocalStorage(tmp_path)
    store.write(
        key_for("traffic", AT), encode(failed("traffic", "u", AT, "opensky: HTTP 429", 429))
    )
    res = ReplaySource(tmp_path).fetch("traffic", AT + timedelta(seconds=30))
    assert not res.ok and "429" in (res.error or "")


def test_replay_corrupt_file_is_a_failure(tmp_path: Path) -> None:
    LocalStorage(tmp_path).write(key_for("metar", AT), b"not gzip")
    res = ReplaySource(tmp_path).fetch("metar", AT)
    assert not res.ok and "unreadable" in (res.error or "")


# --------------------------------------------------------------------------- switches
@pytest.mark.parametrize("make", [lambda: ReplaySource(FIX), lambda: live()])
def test_disabled_feed_is_not_ok(make: Any) -> None:
    src = make()
    src.disable("traffic")
    res = src.fetch("traffic", AT)
    assert not res.ok and "disabled" in (res.error or "") and not res.records
    src.enable("traffic")
    if isinstance(src, ReplaySource):
        assert src.fetch("traffic", AT).ok


def test_disabled_station_is_missing_and_fetch_station_says_not_ok() -> None:
    src = ReplaySource(FIX)
    before = {r.ref.split(":")[1] for r in src.fetch("metar", AT).records}
    assert "KLAL" in before
    src.disable("klal")  # case-insensitive
    after = src.fetch("metar", AT)
    assert after.ok and "KLAL" not in {r.ref.split(":")[1] for r in after.records}
    assert {"KGIF", "KBOW"} <= {r.ref.split(":")[1] for r in after.records}  # others untouched
    one = src.fetch_station("metar", "KLAL", AT)
    assert not one.ok and "KLAL disabled" in (one.error or "")
    assert src.fetch_station("metar", "KGIF", AT).ok
    src.enable("KLAL")
    assert src.fetch_station("metar", "KLAL", AT).ok


def test_station_without_any_report_is_not_ok() -> None:
    # KTIX had no METAR in the recorded window (part-time station): must be explicit
    res = ReplaySource(FIX).fetch_station("metar", "KTIX", AT)
    assert not res.ok and "no metar report for station KTIX" in (res.error or "")


def test_disable_rejects_unknown_names() -> None:
    with pytest.raises(ValueError):
        ReplaySource(FIX).disable("lakeland")


def test_demo_step_5_disable_all_lakeland_stations() -> None:
    src = ReplaySource(FIX)
    for s in ("KLAL", "KGIF", "KBOW"):
        src.disable(s)
    present = {r.ref.split(":")[1] for r in src.fetch("metar", AT).records}
    assert not present & {"KLAL", "KGIF", "KBOW"} and "KTPA" in present


# --------------------------------------------------------------------------- live
@respx.mock
def test_live_sends_user_agent_and_parses() -> None:
    route = respx.get(METAR_URL).mock(return_value=httpx.Response(200, text=metars("KLAL")))
    src = live(user_agent="SkyCheck-I4-test")
    res = src.fetch("metar", AT)
    assert res.ok and len(res.records) == 1
    req = route.calls[0].request
    assert req.headers["user-agent"] == "SkyCheck-I4-test"
    assert req.url.params["ids"].startswith("KTPA,KLAL")


@respx.mock
def test_live_caches_within_a_cycle() -> None:
    route = respx.get(METAR_URL).mock(return_value=httpx.Response(200, text=metars("KLAL")))
    clock = FixedClock(AT)
    src = live(clock)
    src.fetch("metar", AT)
    src.fetch("metar", AT)
    assert route.call_count == 1
    clock.advance(seconds=31)
    src.fetch("metar", AT)
    assert route.call_count == 2


@respx.mock
@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(500, text="boom"),
        httpx.Response(404),
        httpx.Response(200, text="<html>maintenance</html>"),
        httpx.Response(200, text="[]"),
        httpx.ConnectError("down"),
        httpx.ReadTimeout("slow"),
    ],
)
def test_live_failures_are_explicit(response: Any) -> None:
    respx.get(METAR_URL).mock(
        side_effect=response if isinstance(response, Exception) else None,
        return_value=None if isinstance(response, Exception) else response,
    )
    res = live().fetch("metar", AT)
    assert not res.ok and res.error and res.records == []


@respx.mock
def test_429_backs_off_and_stops_calling_until_retry_after() -> None:
    route = respx.get(METAR_URL).mock(
        return_value=httpx.Response(429, headers={"Retry-After": "120"})
    )
    clock = FixedClock(AT)
    src = live(clock)
    first = src.weather.fetch("metar")
    assert not first.ok and first.http_status == 429 and "120s" in (first.error or "")
    clock.advance(seconds=60)
    second = src.weather.fetch("metar")
    assert not second.ok and "backing off" in (second.error or "")
    assert route.call_count == 1  # the second attempt never hit the network
    clock.advance(seconds=61)
    route.mock(return_value=httpx.Response(200, text=metars("KLAL")))
    assert src.weather.fetch("metar").ok and route.call_count == 2


@respx.mock
def test_aviationweather_local_limit_is_enforced() -> None:
    route = respx.get(METAR_URL).mock(return_value=httpx.Response(200, text=metars("KLAL")))
    src = live()
    results = [src.weather.fetch("metar") for _ in range(95)]
    assert sum(r.ok for r in results) == 90 and route.call_count == 90
    assert "rate limit" in (results[-1].error or "")


@respx.mock
def test_live_airspace_is_served_from_the_committed_file_with_no_http() -> None:
    res = live().fetch("airspace", AT)
    assert res.ok and json.loads(res.records[0].payload)["features"]
    assert respx.calls.call_count == 0


# --------------------------------------------------------------------------- OpenSky
def snapshot_body() -> str:
    s = ["abc123", "N1", "US", 1795679328, 1795679328, -81.5, 28.0, 900.0, False, 60.0, 90.0, 0.0,
         None, 950.0, "1200", False, 0]  # fmt: skip
    return json.dumps({"time": 1795679329, "states": [s]})


@respx.mock
def test_opensky_anonymous_has_no_auth_header_and_reads_credits() -> None:
    route = respx.get(STATES_URL).mock(
        return_value=httpx.Response(
            200, text=snapshot_body(), headers={"X-Rate-Limit-Remaining": "398"}
        )
    )
    src = live()
    res = src.fetch("traffic", AT)
    assert res.ok and len(res.records) == 1
    assert "authorization" not in route.calls[0].request.headers
    assert src.opensky.credits_remaining == 398
    assert src.opensky.daily_credits == 400


@respx.mock
def test_opensky_oauth_token_is_cached_and_refreshed() -> None:
    tok = respx.post(AUTH_URL).mock(
        return_value=httpx.Response(200, json={"access_token": "T1", "expires_in": 1800})
    )
    states = respx.get(STATES_URL).mock(return_value=httpx.Response(200, text=snapshot_body()))
    clock = FixedClock(AT)
    src = live(clock, opensky_client_id="id", opensky_client_secret="secret")
    assert src.opensky.authenticated and src.opensky.daily_credits == 4000
    assert src.opensky.fetch().ok
    clock.advance(minutes=10)
    assert src.opensky.fetch().ok
    assert tok.call_count == 1  # cached
    assert states.calls[0].request.headers["authorization"] == "Bearer T1"
    body = tok.calls[0].request.content.decode()
    assert "grant_type=client_credentials" in body and "client_id=id" in body
    clock.advance(minutes=25)  # inside the refresh margin of a 30-minute token
    tok.mock(return_value=httpx.Response(200, json={"access_token": "T2", "expires_in": 1800}))
    assert src.opensky.fetch().ok
    assert tok.call_count == 2
    assert states.calls[-1].request.headers["authorization"] == "Bearer T2"


@respx.mock
def test_opensky_token_failure_is_explicit_and_skips_the_data_call() -> None:
    respx.post(AUTH_URL).mock(return_value=httpx.Response(401, json={"error": "invalid_client"}))
    states = respx.get(STATES_URL).mock(return_value=httpx.Response(200, text=snapshot_body()))
    res = live(opensky_client_id="id", opensky_client_secret="bad").fetch("traffic", AT)
    assert not res.ok and "token" in (res.error or "")
    assert states.call_count == 0


@respx.mock
def test_opensky_401_refreshes_the_token_once() -> None:
    respx.post(AUTH_URL).mock(
        return_value=httpx.Response(200, json={"access_token": "T", "expires_in": 1800})
    )
    states = respx.get(STATES_URL).mock(
        side_effect=[httpx.Response(401), httpx.Response(200, text=snapshot_body())]
    )
    src = live(opensky_client_id="id", opensky_client_secret="s")
    assert src.opensky.fetch().ok and states.call_count == 2


@respx.mock
def test_opensky_stops_when_credits_run_out_and_honours_429() -> None:
    route = respx.get(STATES_URL).mock(
        return_value=httpx.Response(
            200, text=snapshot_body(), headers={"X-Rate-Limit-Remaining": str(CREDIT_RESERVE)}
        )
    )
    clock = FixedClock(AT)
    src = live(clock)
    assert src.opensky.fetch().ok
    out = src.opensky.fetch()
    assert not out.ok and "credit budget" in (out.error or "")
    assert route.call_count == 1

    respx.get(STATES_URL).mock(
        return_value=httpx.Response(429, headers={"X-Rate-Limit-Retry-After-Seconds": "3600"})
    )
    src2 = live(clock)
    assert src2.opensky.fetch().http_status == 429
    assert "backing off" in (src2.opensky.fetch().error or "")


@respx.mock
def test_opensky_empty_sky_is_a_failure() -> None:
    respx.get(STATES_URL).mock(
        return_value=httpx.Response(200, json={"time": 1795679329, "states": None})
    )
    res = live().fetch("traffic", AT)
    assert not res.ok and "no aircraft" in (res.error or "")


# --------------------------------------------------------------------------- live smoke
@pytest.mark.network
def test_live_metar_smoke() -> None:
    from skycheck.clock import SystemClock

    res = LiveSource(SystemClock(), data_dir=REPO_ROOT / "data").fetch("metar", AT)
    assert res.ok and res.records


# --------------------------------------------------------------------------- M0 review fixes
def test_all_stations_disabled_is_not_ok_and_lists_every_station() -> None:
    src = ReplaySource(FIX)
    for s in STATIONS:
        src.disable(s)
    for feed in ("metar", "taf"):
        res = src.fetch(feed, AT)  # type: ignore[arg-type]
        assert not res.ok and not res.records
        assert res.error == "all stations disabled or missing"
        assert set(res.missing_stations) == set(STATIONS)


def test_some_stations_disabled_are_listed_as_missing() -> None:
    src = ReplaySource(FIX)
    src.disable("KLAL")
    res = src.fetch("metar", AT)
    assert res.ok and "KLAL" in res.missing_stations


@respx.mock
def test_aviationweather_response_missing_stations_are_listed() -> None:
    respx.get(METAR_URL).mock(return_value=httpx.Response(200, text=metars("KLAL", "KTPA")))
    res = live().fetch("metar", AT)
    assert res.ok
    assert res.missing_stations == tuple(s for s in STATIONS if s not in ("KLAL", "KTPA"))


def test_disabled_feed_is_built_as_failed() -> None:
    src = live()
    src.disable("metar")
    res = src.fetch("metar", AT)
    assert not res.ok and res.missing_stations == ()


@respx.mock
def test_empty_gairmet_is_a_failure_but_empty_cwa_and_pirep_are_not() -> None:
    empty = httpx.Response(200, json={"type": "FeatureCollection", "features": []})
    respx.get("https://aviationweather.gov/api/data/gairmet").mock(return_value=empty)
    respx.get("https://aviationweather.gov/api/data/cwa").mock(return_value=empty)
    respx.get("https://aviationweather.gov/api/data/pirep").mock(return_value=empty)
    src = live()
    assert not src.fetch("gairmet", AT).ok
    assert src.fetch("cwa", AT).ok
    assert src.fetch("pirep", AT).ok


def _write_traffic(root: Path, when: datetime) -> None:
    raw = RawFetch("traffic", STATES_URL, when, ok=True, http_status=200, payload=snapshot_body())
    LocalStorage(root).write(key_for("traffic", when), encode(raw))


def test_replayed_traffic_older_than_five_minutes_is_not_ok(tmp_path: Path) -> None:
    _write_traffic(tmp_path, AT)
    src = ReplaySource(tmp_path)
    assert src.fetch("traffic", AT + timedelta(minutes=4)).ok
    stale = src.fetch("traffic", AT + timedelta(minutes=6))
    assert not stale.ok and "gap" in (stale.error or "")


def test_replayed_weather_gap_uses_the_weather_threshold(tmp_path: Path) -> None:
    raw = RawFetch("metar", METAR_URL, AT, ok=True, payload=metars("KLAL"))
    LocalStorage(tmp_path).write(key_for("metar", AT), encode(raw))
    src = ReplaySource(tmp_path)
    assert src.fetch("metar", AT + timedelta(minutes=29)).ok
    assert not src.fetch("metar", AT + timedelta(minutes=31)).ok


def test_replay_non_utc_at_near_midnight_finds_the_utc_day_folder(tmp_path: Path) -> None:
    t = datetime(2026, 11, 26, 0, 2, tzinfo=UTC)  # folder 2026-11-26
    raw = RawFetch("metar", METAR_URL, t, ok=True, payload=metars("KLAL"))
    LocalStorage(tmp_path).write(key_for("metar", t), encode(raw))
    est = timezone(timedelta(hours=-5))
    at = datetime(2026, 11, 25, 19, 5, tzinfo=est)  # = 00:05Z on the 26th
    assert ReplaySource(tmp_path).fetch("metar", at).ok


@respx.mock
def test_opensky_credit_block_expires_after_retry_after_or_one_hour() -> None:
    low = {"X-Rate-Limit-Remaining": str(CREDIT_RESERVE)}
    route = respx.get(STATES_URL).mock(
        return_value=httpx.Response(
            200, text=snapshot_body(), headers={**low, "Retry-After": "120"}
        )
    )
    clock = FixedClock(AT)
    src = live(clock)
    assert src.opensky.fetch().ok and route.call_count == 1
    clock.advance(seconds=119)
    assert not src.opensky.fetch().ok and route.call_count == 1
    clock.advance(seconds=2)
    route.mock(
        return_value=httpx.Response(
            200, text=snapshot_body(), headers={"X-Rate-Limit-Remaining": "300"}
        )
    )
    assert src.opensky.fetch().ok and route.call_count == 2
    assert src.opensky.credits_remaining == 300

    # no Retry-After header: one hour
    route.mock(return_value=httpx.Response(200, text=snapshot_body(), headers=low))
    assert src.opensky.fetch().ok and route.call_count == 3
    clock.advance(minutes=59)
    assert not src.opensky.fetch().ok and route.call_count == 3
    clock.advance(minutes=2)
    assert src.opensky.fetch().ok and route.call_count == 4
