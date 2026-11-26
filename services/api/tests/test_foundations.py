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
    pattern = re.compile(r"datetime\.(now|utcnow|today)\(|\btime\.time\(|date\.today\(")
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
