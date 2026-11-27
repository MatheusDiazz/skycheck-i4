"""M0 foundation tests: clock discipline, contracts, app roles, OpenAPI export."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from skycheck import contracts
from skycheck.api.export_openapi import build, contract_models
from skycheck.api.main import create_app
from skycheck.clock import FixedClock, ReplayClock
from skycheck.config import Settings
from skycheck.ingest.source import FeedResult

PKG = Path(__file__).resolve().parents[1] / "skycheck"
T0 = datetime(2025, 7, 14, 18, 40, tzinfo=UTC)


def test_wall_clock_only_in_clock_module() -> None:
    """AGENTS.md §6: nothing outside clock.py reads the wall clock."""
    pattern = re.compile(
        r"datetime\.(now|utcnow|today)\(|\btime\.(time|time_ns|gmtime|localtime)\(|date\.today\("
    )
    offenders = [
        str(p.relative_to(PKG))
        for p in PKG.rglob("*.py")
        if p.name != "clock.py" and pattern.search(p.read_text())
    ]
    assert offenders == []


def test_gemini_sdk_only_in_wrapper() -> None:
    """AGENTS.md §5: only llm/gemini.py imports google.genai."""
    pattern = re.compile(
        r"^\s*(from google(\.genai)? import genai|import google\.genai|from google\.genai)", re.M
    )
    offenders = [
        str(p.relative_to(PKG))
        for p in PKG.rglob("*.py")
        if p.relative_to(PKG).as_posix() != "llm/gemini.py" and pattern.search(p.read_text())
    ]
    assert offenders == []


def test_replay_clock_rejects_naive_and_fast() -> None:
    with pytest.raises(ValueError):
        ReplayClock(start=datetime(2025, 7, 14, 18, 40))  # noqa: DTZ001
    with pytest.raises(ValueError):
        ReplayClock(start=T0, speed=11)
    assert ReplayClock(start=T0, speed=10).now() >= T0


def test_fixed_clock_advances() -> None:
    c = FixedClock(T0)
    c.advance(minutes=5)
    assert c.now() == T0 + timedelta(minutes=5)


def test_failed_feed_must_be_explicit() -> None:
    with pytest.raises(ValueError):
        FeedResult(feed="metar", ok=False, fetched_at=T0)  # no error given
    ok = FeedResult(feed="metar", ok=False, fetched_at=T0, error="timeout")
    assert not ok.records


def test_flight_contract_enforces_fdot_envelope() -> None:
    with pytest.raises(ValidationError):
        contracts.Flight(
            id="SIM-1",
            route_id="ORL-TPA",
            origin="ORL",
            destination="TPA",
            departure_at=T0,
            cruise_mph=250,
            cruise_alt_ft=2000,
            timings=[],
            status="green",
            state="scheduled",
        )


def test_contracts_forbid_extra_fields() -> None:
    with pytest.raises(ValidationError):
        contracts.AlternativeChoice(departure_at=T0, destination="TPA", surprise=1)  # type: ignore[call-arg]


@pytest.mark.parametrize(
    "role,ok_path,missing_path",
    [
        ("api", "/api/health", "/internal/health"),
        ("worker", "/internal/health", "/api/health"),
    ],
)
def test_role_mounts_only_its_routers(role: str, ok_path: str, missing_path: str) -> None:
    app = create_app(Settings(skycheck_role=role), FixedClock(T0))  # type: ignore[arg-type]
    client = TestClient(app)
    r = client.get(ok_path)
    assert r.status_code == 200
    assert r.json()["now"].startswith("2025-07-14T18:40")
    assert "Prototype" in r.json()["prototype_notice"]
    assert client.get(missing_path).status_code == 404


def test_openapi_contains_every_contract() -> None:
    schemas = build()["components"]["schemas"]
    for model in contract_models():
        assert model.__name__ in schemas, model.__name__


def test_committed_openapi_is_current() -> None:
    committed = Path(__file__).resolve().parents[1] / "openapi.json"
    assert json.loads(committed.read_text()) == json.loads(json.dumps(build(), sort_keys=True)), (
        "openapi.json is stale: run `uv run python -m skycheck.api.export_openapi > openapi.json`"
    )


# ---------------------------------------------------------------- M0 safety-review fixes
REPO = Path(__file__).resolve().parents[3]


def _status(**kw: object) -> contracts.SegmentStatus:
    base: dict[str, object] = dict(
        segment_id="LAL-TPA",
        valid_at=T0,
        color="green",
        weather_color="green",
        traffic_color="green",
        hits=[],
        p_below_limits=0.1,
        stations=["KLAL", "KTPA"],
    )
    base.update(kw)
    return contracts.SegmentStatus(**base)  # type: ignore[arg-type]


def test_segment_green_requires_prediction() -> None:
    with pytest.raises(ValidationError, match="prediction"):
        _status(p_below_limits=None)


def test_segment_color_must_be_worst_of_components() -> None:
    with pytest.raises(ValidationError, match="worst"):
        _status(color="green", traffic_color="red")


def test_segment_missing_station_forces_red_and_needs_stations() -> None:
    with pytest.raises(ValidationError):
        _status(missing_stations=["KBOW"])
    with pytest.raises(ValidationError):
        _status(stations=[])
    hit = contracts.RuleHit(
        rule_id="NO_DATA",
        color="red",
        message="no data from KBOW",
        threshold_source="SkyCheck spec",
    )
    ok = _status(
        color="red",
        weather_color="red",
        hits=[hit],
        stations=["KLAL", "KBOW"],
        missing_stations=["KBOW"],
    )
    assert ok.color == "red"


def test_missing_stations_must_be_assigned_and_carry_no_data_hit() -> None:
    no_data = contracts.RuleHit(
        rule_id="NO_DATA", color="red", message="no data", threshold_source="SkyCheck spec"
    )
    vis = contracts.RuleHit(
        rule_id="VIS_LT_3", color="red", message="vis", threshold_source="FDOT plan p.26"
    )
    red = dict(color="red", weather_color="red")
    with pytest.raises(ValidationError, match="subset"):
        _status(**red, hits=[no_data], missing_stations=["KXXX"])
    with pytest.raises(ValidationError, match="NO_DATA"):
        _status(**red, hits=[vis], missing_stations=["KLAL"])
    with pytest.raises(ValidationError, match="NO_DATA"):  # red only via traffic is not enough
        _status(
            color="red",
            weather_color="yellow",
            traffic_color="red",
            hits=[no_data],
            missing_stations=["KLAL"],
        )


def test_no_prediction_needs_explicit_hit() -> None:
    np_hit = contracts.RuleHit(
        rule_id="NO_PREDICTION",
        color="yellow",
        message="no forecast model yet",
        threshold_source="SkyCheck spec",
    )
    with pytest.raises(ValidationError, match="NO_PREDICTION"):
        _status(color="yellow", weather_color="yellow", p_below_limits=None)
    ok = _status(color="yellow", weather_color="yellow", p_below_limits=None, hits=[np_hit])
    assert ok.color == "yellow"


def test_threshold_source_is_a_closed_set() -> None:
    from skycheck.core import thresholds as th

    with pytest.raises(ValueError):
        th.Threshold(1, "mi", "my guess")  # type: ignore[arg-type]
    assert {th.VIS_MIN.source, th.P_BELOW_RED.source} <= th.ALLOWED_SOURCES


def _req(**kw: object) -> contracts.DecisionRequest:
    base: dict[str, object] = dict(
        action="approve", user="ana", role="dispatcher", shown_snapshot_sha256="a" * 64
    )
    base.update(kw)
    return contracts.DecisionRequest(**base)  # type: ignore[arg-type]


def test_override_needs_reason_and_a_different_supervisor() -> None:
    with pytest.raises(ValidationError, match="reason"):
        _req(action="override_approve", confirmed_by="bo", confirmed_by_role="supervisor")
    with pytest.raises(ValidationError, match="different"):
        _req(
            action="override_approve",
            reason="x",
            confirmed_by=" ANA ",
            confirmed_by_role="supervisor",
        )
    with pytest.raises(ValidationError, match="supervisor"):
        _req(action="override_approve", reason="x", confirmed_by="bo")
    assert (
        _req(
            action="override_approve",
            reason="cells moving away",
            confirmed_by="bo",
            confirmed_by_role="supervisor",
        ).confirmed_by
        == "bo"
    )


def test_hold_needs_reason_code_and_hash_is_hex() -> None:
    with pytest.raises(ValidationError):
        _req(action="hold")
    with pytest.raises(ValidationError):
        _req(shown_snapshot_sha256="not-a-hash")


def test_fact_sim_has_no_default() -> None:
    with pytest.raises(ValidationError):
        contracts.Fact(id="F1", kind="metar", text="t", values={}, source="s", observed_at=T0)  # type: ignore[call-arg]


def test_runtime_never_imports_models_or_scripts() -> None:
    pattern = re.compile(r"^\s*(from|import)\s+(models|scripts)\b", re.M)
    offenders = [
        str(p.relative_to(PKG)) for p in PKG.rglob("*.py") if pattern.search(p.read_text())
    ]
    assert offenders == []


def test_no_threshold_literals_in_screen() -> None:
    src = (REPO / "models/demo_day/screen.py").read_text()
    assert not re.search(r"^(SCREEN_MIN_\w+|STALE_\w+)\s*=\s*[\d.]+\s*$", src, re.M)


def test_hashing_is_canonical() -> None:
    from skycheck.hashing import sha256_of

    a = contracts.AlternativeChoice(departure_at=T0, destination="TPA")
    b = contracts.AlternativeChoice(destination="TPA", departure_at=T0)
    assert sha256_of(a) == sha256_of(b) and len(sha256_of(a)) == 64
