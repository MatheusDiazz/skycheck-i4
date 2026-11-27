"""M10: the demo runs with the network unplugged (replay fixtures + MockProvider).

Every outbound socket connection is refused; a demo-day replay cycle and every public
route the demo uses must still work. Only loopback is allowed (TestClient is in-process).
"""

from __future__ import annotations

import socket
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient

from skycheck.api.main import create_app
from skycheck.clock import FixedClock
from skycheck.config import REPO_ROOT, Settings
from skycheck.contracts import CycleResult
from skycheck.cycle import run_cycle
from skycheck.ingest.sources import ReplaySource
from skycheck.store.cycle_store import MemoryCycleStore
from skycheck.store.db import make_engine
from skycheck.store.repo import Repository

DATA = REPO_ROOT / "data"
PACK = DATA / "fixtures" / "demo-day" / "recordings"
AT = datetime(2026, 6, 18, 17, 30, tzinfo=UTC)


class NetworkUnplugged(AssertionError):
    pass


@pytest.fixture
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    real_connect = socket.socket.connect

    def guarded(self: socket.socket, address: Any) -> Any:
        host = address[0] if isinstance(address, tuple) else address
        if isinstance(host, str) and host in ("127.0.0.1", "::1", "localhost"):
            return real_connect(self, address)
        raise NetworkUnplugged(f"outbound connection attempted: {address!r}")

    def no_dns(*a: Any, **k: Any) -> Any:
        raise NetworkUnplugged(f"DNS lookup attempted: {a[:1]!r}")

    monkeypatch.setattr(socket.socket, "connect", guarded)
    monkeypatch.setattr(socket, "getaddrinfo", no_dns)
    monkeypatch.setattr(socket, "create_connection", no_dns)


def test_demo_day_runs_with_the_network_unplugged(no_network: None) -> None:
    settings = Settings(
        skycheck_role="api",
        database_url="sqlite:///:memory:",
        llm_provider="mock",
        skycheck_source="replay",
    )
    res: CycleResult = run_cycle(
        ReplaySource(PACK, data_dir=DATA),
        FixedClock(AT),
        data_dir=DATA,
        source_kind="replay",
        replay_date="2026-06-18",
    )
    assert res.statuses and res.flights
    store = MemoryCycleStore()
    store.put(res)
    app = create_app(
        settings,
        FixedClock(res.written_at + timedelta(minutes=1)),
        store,
        repo=Repository(make_engine(settings)),
    )
    c = TestClient(app)
    for path in (
        "/api/corridor",
        "/api/corridor?at=60",
        "/api/flights",
        "/api/freshness",
        "/api/alerts",
        "/api/accuracy",
        "/api/replay",
        "/api/roster",
        "/api/decisions",
        "/api/layers/corridor",
        "/api/layers/airspace",
        "/api/layers/troutes",
        "/api/layers/entry_exit",
    ):
        r = c.get(path)
        assert r.status_code == 200, (path, r.status_code, r.text[:200])
    fid = res.flights[0].flight.id
    b = c.get(f"/api/flights/{fid}/briefing")
    assert b.status_code == 200, b.text[:300]
    q = c.post(f"/api/flights/{fid}/question", json={"question": "What if I leave at 3:30?"})
    assert q.status_code == 200, q.text[:300]
    a = c.post(f"/api/flights/{fid}/alternatives", json={})
    assert a.status_code == 200, a.text[:300]
