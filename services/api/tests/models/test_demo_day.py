"""Demo-day screen (models/demo_day/screen.py) on the committed fixture, plus fetch planning."""

from __future__ import annotations

import importlib.util
import sys
from datetime import date
from pathlib import Path

import pytest
from models.demo_day import screen

REPO_ROOT = Path(__file__).resolve().parents[4]
FIXTURE = REPO_ROOT / "data" / "fixtures" / "demo-day" / "metar.csv"
DEMO_DAY = date(2026, 6, 18)  # ADR 0001 (proposed)


@pytest.fixture(scope="module")
def fixture_data() -> dict[str, list[screen.Obs]]:
    return screen.load(FIXTURE)


def test_fixture_small_and_complete() -> None:
    assert FIXTURE.stat().st_size < 200_000
    header = FIXTURE.read_text().splitlines()[0]
    assert header == "station,valid,lon,lat,metar"


def test_fixture_has_all_nine_stations(fixture_data: dict[str, list[screen.Obs]]) -> None:
    assert set(fixture_data) == set(screen.STATIONS)


def test_demo_day_is_a_candidate(fixture_data: dict[str, list[screen.Obs]]) -> None:
    c = screen.evaluate(DEMO_DAY, fixture_data)
    assert c is not None
    assert c.lal_first_hazard == "1830Z"  # KLAL +TSRA 2SM, 2:30 p.m. EDT
    assert "TPA" in c.partner_ts
    assert c.all_vfr_before
    assert c.direction == "west->east"
    assert c.nodata_minutes == {}  # no station would be NO_DATA in the window


def test_quiet_day_is_not_a_candidate(fixture_data: dict[str, list[screen.Obs]]) -> None:
    # The fixture holds no reports for this day, so there is no KLAL TS.
    assert screen.evaluate(date(2026, 6, 17), fixture_data) is None


def _load_fetch_history():  # type: ignore[no-untyped-def]
    path = REPO_ROOT / "scripts" / "fetch_history.py"
    spec = importlib.util.spec_from_file_location("fetch_history", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["fetch_history"] = mod  # dataclasses look the module up by name
    spec.loader.exec_module(mod)
    return mod


def test_fetch_plan_respects_iem_limits() -> None:
    fh = _load_fetch_history()
    chunks = fh.pirep_chunks(fh.PIREP_START, fh.PIREP_END)
    assert chunks[0][0] == date(2025, 6, 1) and chunks[-1][1] == date(2025, 10, 1)
    assert all((b - a).days <= 120 for a, b in chunks)
    assert all(chunks[i][1] == chunks[i + 1][0] for i in range(len(chunks) - 1))
    url = fh.metar_url()
    assert url.count("station=") == 9 and "sts=2024-11-01" in url and "ets=2026-11-01" in url
    assert "@" not in fh.USER_AGENT  # no personal data
