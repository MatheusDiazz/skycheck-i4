"""Parsers: recorded real payloads, malformed input, missing fields, stale timestamps.

No network. Failures must be explicit (`ok=False` + error), never an empty success.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest

from skycheck.config import REPO_ROOT
from skycheck.ingest.aviationweather import (
    STATIONS,
    parse_cwa,
    parse_gairmet,
    parse_metar,
    parse_pirep,
    parse_taf,
    request_for,
)
from skycheck.ingest.opensky import parse_states
from skycheck.ingest.parse import parse_raw
from skycheck.ingest.raw import RawFetch
from skycheck.ingest.sources import ReplaySource

FIX = REPO_ROOT / "data" / "fixtures" / "recordings"
T0 = datetime(2026, 11, 26, 8, 0, tzinfo=UTC)


def raw(feed: Any, payload: str | None, *, ok: bool = True, error: str | None = None) -> RawFetch:
    return RawFetch(feed=feed, url="u", fetched_at=T0, ok=ok, payload=payload, error=error)


def metar(**over: Any) -> dict[str, Any]:
    e: dict[str, Any] = {
        "icaoId": "KLAL",
        "obsTime": 1795678500,
        "rawOb": "METAR KLAL 260735Z AUTO 33008KT 8SM OVC005 A2978",
        "visib": 8,
        "clouds": [{"cover": "OVC", "base": 500}],
    }
    e.update(over)
    return e


# --------------------------------------------------------------------------- recorded payloads
def test_recorded_day_parses_for_every_feed() -> None:
    src = ReplaySource(FIX)
    for feed in ("metar", "taf", "pirep", "gairmet", "traffic"):
        res = src.fetch(feed, T0)  # type: ignore[arg-type]
        assert res.ok, (feed, res.error)
        assert res.records, feed
        assert all(r.feed == feed for r in res.records)
    metar_res = src.fetch("metar", T0)
    # raw_ref evidence: the payload still contains the original METAR text
    first = json.loads(metar_res.records[0].payload)
    assert first["rawOb"].startswith(("METAR", "SPECI"))
    assert metar_res.records[0].ref.startswith("metar:K")
    assert {r.ref.split(":")[1] for r in metar_res.records} <= set(STATIONS)


def test_cwa_with_no_active_advisories_is_a_real_empty_success() -> None:
    res = ReplaySource(FIX).fetch("cwa", T0)
    assert res.ok and res.records == []


def test_request_urls_use_the_documented_endpoints() -> None:
    url, params = request_for("metar")
    assert url == "https://aviationweather.gov/api/data/metar"
    assert params["ids"] == ",".join(STATIONS) and params["format"] == "json"
    assert request_for("pirep")[1]["bbox"] == "27.0,-83.3,29.4,-79.9"  # corridor box + 0.5 deg
    assert request_for("cwa")[1]["hazard"] == "ts"
    with pytest.raises(ValueError):
        request_for("traffic")


# --------------------------------------------------------------------------- METAR / TAF
def test_metar_keeps_record_with_missing_visibility_for_freshness_to_judge() -> None:
    """The parser must not hide a METAR lacking `visib`; core/freshness turns it into NO_DATA."""
    e = metar()
    del e["visib"]
    res = parse_metar(raw("metar", json.dumps([e])))
    assert res.ok and len(res.records) == 1
    assert "visib" not in json.loads(res.records[0].payload)


def test_metar_observed_at_is_the_observation_time_not_fetch_time() -> None:
    """Stale timestamps survive parsing so the 90-minute rule can fire."""
    old = metar(obsTime=int(datetime(2026, 11, 26, 3, 0, tzinfo=UTC).timestamp()))
    res = parse_metar(raw("metar", json.dumps([old])))
    assert res.records[0].observed_at == datetime(2026, 11, 26, 3, 0, tzinfo=UTC)
    assert res.fetched_at == T0
    assert res.records[0].ref == "metar:KLAL:202611260300Z"


def test_metar_falls_back_to_report_time() -> None:
    e = metar(reportTime="2026-11-26T07:35:00.000Z")
    del e["obsTime"]
    res = parse_metar(raw("metar", json.dumps([e])))
    assert res.records[0].observed_at == datetime(2026, 11, 26, 7, 35, tzinfo=UTC)


@pytest.mark.parametrize(
    "bad",
    [
        metar(icaoId=None),
        metar(icaoId="LAL"),
        metar(icaoId=5),
        {"icaoId": "KLAL"},  # no time at all
        metar(obsTime="garbage", reportTime=None),
        metar(obsTime=True),
        "a string",
        None,
        12,
    ],
)
def test_metar_all_entries_malformed_is_a_failure_not_an_empty_list(bad: Any) -> None:
    res = parse_metar(raw("metar", json.dumps([bad])))
    assert not res.ok and res.error and not res.records


def test_metar_partial_garbage_keeps_the_good_entries() -> None:
    res = parse_metar(raw("metar", json.dumps([metar(), {"nope": 1}, metar(icaoId="KTPA")])))
    assert res.ok
    assert sorted(r.ref.split(":")[1] for r in res.records) == ["KLAL", "KTPA"]


def test_metar_duplicates_collapse() -> None:
    res = parse_metar(raw("metar", json.dumps([metar(), metar()])))
    assert len(res.records) == 1


@pytest.mark.parametrize(
    "body", ["", "not json", "{", "<html>502</html>", '{"error": "x"}', "null"]
)
def test_metar_unparseable_or_wrong_shape_fails(body: str) -> None:
    res = parse_metar(raw("metar", body))
    assert not res.ok and res.error


def test_empty_metar_and_taf_lists_are_failures() -> None:
    """An empty METAR answer must never read as 'no weather problems'."""
    assert not parse_metar(raw("metar", "[]")).ok
    assert not parse_taf(raw("taf", "[]")).ok


def test_failed_fetch_passes_its_error_through() -> None:
    res = parse_raw(raw("metar", None, ok=False, error="HTTP 503"))
    assert not res.ok and res.error == "HTTP 503"


def test_taf_parse() -> None:
    taf = {"icaoId": "KTPA", "issueTime": "2026-11-26T05:23:00.000Z", "rawTAF": "TAF KTPA ..."}
    res = parse_taf(raw("taf", json.dumps([taf, {"icaoId": "KMCO"}])))
    assert res.ok and [r.ref for r in res.records] == ["taf:KTPA:202611260523Z"]
    assert res.records[0].observed_at == datetime(2026, 11, 26, 5, 23, tzinfo=UTC)


# --------------------------------------------------------------------------- GeoJSON feeds
def fc(*features: Any) -> str:
    return json.dumps({"type": "FeatureCollection", "features": list(features)})


def test_pirep_parse_and_malformed() -> None:
    good = {
        "type": "Feature",
        "properties": {
            "rawOb": "UA /OV KMCO /TM 0649 /SK BKN005",
            "obsTime": "2026-11-26T06:49:00.000Z",
        },
        "geometry": {"type": "Point", "coordinates": [-81.3, 28.4]},
    }
    no_text = {"type": "Feature", "properties": {"obsTime": "2026-11-26T06:49:00.000Z"}}
    no_time = {"type": "Feature", "properties": {"rawOb": "UA x"}}
    res = parse_pirep(raw("pirep", fc(good, no_text, no_time, "x")))
    assert res.ok and len(res.records) == 1
    assert res.records[0].observed_at == datetime(2026, 11, 26, 6, 49, tzinfo=UTC)
    assert json.loads(res.records[0].payload)["properties"]["rawOb"].startswith("UA /OV")
    assert not parse_pirep(raw("pirep", fc(no_text))).ok  # only garbage: failure


def test_pirep_no_reports_is_a_valid_empty_success() -> None:
    res = parse_pirep(raw("pirep", fc()))
    assert res.ok and res.records == []


@pytest.mark.parametrize("body", ["{}", '{"features": "x"}', "[]", "garbage"])
def test_geojson_feeds_reject_wrong_shapes(body: str) -> None:
    for fn, feed in ((parse_pirep, "pirep"), (parse_cwa, "cwa"), (parse_gairmet, "gairmet")):
        assert not fn(raw(feed, body)).ok


def test_gairmet_and_cwa_parse() -> None:
    g = {"properties": {"hazard": "IFR", "issueTime": "2026-11-26T07:08:00.000Z"}, "geometry": None}
    res = parse_gairmet(raw("gairmet", fc(g, {"properties": {"hazard": "IFR"}})))
    assert res.ok and len(res.records) == 1 and res.records[0].ref.startswith("gairmet:IFR:")
    c = {"properties": {"hazard": "TS", "issueTime": "2026-11-26T07:00:00Z"}}
    cres = parse_cwa(raw("cwa", fc(c)))
    assert cres.ok and cres.records[0].observed_at == datetime(2026, 11, 26, 7, 0, tzinfo=UTC)
    # unknown CWA timestamp fields fall back to the fetch time
    odd = parse_cwa(raw("cwa", fc({"properties": {"hazard": "TS"}})))
    assert odd.records[0].observed_at == T0


# --------------------------------------------------------------------------- OpenSky
def state(icao: str = "abc123", last_contact: Any = 1795679328) -> list[Any]:
    return [icao, "N123 ", "United States", 1795679328, last_contact, -81.5, 28.0, 900.0,
            False, 60.0, 90.0, 0.0, None, 950.0, "1200", False, 0]  # fmt: skip


def snapshot(states: Any, t: Any = 1795679329) -> str:
    return json.dumps({"time": t, "states": states})


def test_opensky_parse_keeps_raw_state_vector() -> None:
    res = parse_states(raw("traffic", snapshot([state(), state("def456")])))
    assert res.ok and len(res.records) == 2
    r = res.records[0]
    assert r.ref == "traffic:abc123:1795679329"
    assert r.observed_at == datetime.fromtimestamp(1795679328, UTC)
    assert json.loads(r.payload)[5] == -81.5


def test_opensky_missing_contact_time_falls_back_to_snapshot_time() -> None:
    s = state(last_contact=None)
    s[3] = None
    res = parse_states(raw("traffic", snapshot([s])))
    assert res.records[0].observed_at == datetime.fromtimestamp(1795679329, UTC)


@pytest.mark.parametrize(
    "body",
    [
        json.dumps(
            {"time": 1795679329, "states": None}
        ),  # empty sky is a feed gap, not "no traffic"
        snapshot([]),
        snapshot([["short"]]),
        snapshot([[1] * 17]),
        snapshot("states"),
        json.dumps({"states": [state()]}),  # no snapshot time
        json.dumps([1]),
        "<html>",
        "",
    ],
)
def test_opensky_bad_responses_fail_explicitly(body: str) -> None:
    res = parse_states(raw("traffic", body))
    assert not res.ok and res.error and not res.records


def test_opensky_http_failure_passes_through() -> None:
    res = parse_states(raw("traffic", None, ok=False, error="opensky: HTTP 429, retry after 30s"))
    assert not res.ok and "429" in (res.error or "")
