"""Where the worker publishes each CycleResult and the public API reads it.

Cloud Run services share no disk, so in the cloud this is a GCS object written by the
worker (objectUser) and read by the API (objectViewer only). Locally it is a file.

The simulated-outage switches (`SwitchState`) live next to the result, so a disable on one
worker instance is honored by the next cycle on any other instance.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Protocol

from skycheck.config import Settings
from skycheck.contracts import CycleResult, ReplayRequest, SwitchState

LOG = logging.getLogger(__name__)

LATEST_KEY = "cycles/latest.json"
SWITCHES_KEY = "cycles/switches.json"
REPLAY_KEY = "cycles/replay.json"


class CycleStore(Protocol):
    def put(self, result: CycleResult) -> None: ...

    def latest(self) -> CycleResult | None:
        """The most recent result, or None if no cycle has run yet."""
        ...

    def load_switches(self) -> SwitchState: ...

    def save_switches(self, state: SwitchState) -> None: ...

    def load_replay(self) -> ReplayRequest | None:
        """The replay selection made through POST /api/replay (None = never selected:
        the environment's SKYCHECK_SOURCE / SKYCHECK_REPLAY_* apply). ADR 0010."""
        ...

    def save_replay(self, selection: ReplayRequest) -> None: ...


class LocalCycleStore:
    def __init__(self, directory: Path) -> None:
        self._dir = directory

    @property
    def _latest(self) -> Path:
        return self._dir / "latest.json"

    @property
    def _switches(self) -> Path:
        return self._dir / "switches.json"

    @property
    def _replay(self) -> Path:
        return self._dir / "replay.json"

    def _write(self, path: Path, text: str) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(text)
        tmp.replace(path)  # atomic on POSIX

    def put(self, result: CycleResult) -> None:
        self._write(self._latest, result.model_dump_json(indent=2))

    def latest(self) -> CycleResult | None:
        if not self._latest.exists():
            return None
        return CycleResult.model_validate_json(self._latest.read_text())

    def load_switches(self) -> SwitchState:
        if not self._switches.exists():
            return SwitchState()
        return SwitchState.model_validate_json(self._switches.read_text())

    def save_switches(self, state: SwitchState) -> None:
        self._write(self._switches, state.model_dump_json(indent=2))

    def load_replay(self) -> ReplayRequest | None:
        if not self._replay.exists():
            return None
        return ReplayRequest.model_validate_json(self._replay.read_text())

    def save_replay(self, selection: ReplayRequest) -> None:
        self._write(self._replay, selection.model_dump_json(indent=2))


class MemoryCycleStore:
    """For tests."""

    def __init__(self) -> None:
        self.items: list[CycleResult] = []
        self.switches = SwitchState()
        self.replay: ReplayRequest | None = None

    def put(self, result: CycleResult) -> None:
        self.items.append(result)

    def latest(self) -> CycleResult | None:
        return self.items[-1] if self.items else None

    def load_switches(self) -> SwitchState:
        return self.switches

    def save_switches(self, state: SwitchState) -> None:
        self.switches = state

    def load_replay(self) -> ReplayRequest | None:
        return self.replay

    def save_replay(self, selection: ReplayRequest) -> None:
        self.replay = selection


class GcsCycleStore:
    """`cycles/latest.json` and `cycles/switches.json` in `gs://${GCP_PROJECT}-skycheck`.

    The worker's service account is objectUser on the bucket; the API's is objectViewer, so
    the API can only ever call `latest()` / `load_switches()` successfully.
    """

    def __init__(self, bucket: str, client: Any | None = None) -> None:
        if client is None:
            from google.cloud import storage

            client = storage.Client()
        self._bucket = client.bucket(bucket)

    def _read(self, key: str) -> str | None:
        blob = self._bucket.blob(key)
        if not blob.exists():
            return None
        return str(blob.download_as_text())

    def _write(self, key: str, text: str) -> None:
        self._bucket.blob(key).upload_from_string(text, content_type="application/json")

    def put(self, result: CycleResult) -> None:
        self._write(LATEST_KEY, result.model_dump_json(indent=2))

    def latest(self) -> CycleResult | None:
        text = self._read(LATEST_KEY)
        return None if text is None else CycleResult.model_validate_json(text)

    def load_switches(self) -> SwitchState:
        text = self._read(SWITCHES_KEY)
        return SwitchState() if text is None else SwitchState.model_validate_json(text)

    def save_switches(self, state: SwitchState) -> None:
        self._write(SWITCHES_KEY, state.model_dump_json(indent=2))

    def load_replay(self) -> ReplayRequest | None:
        text = self._read(REPLAY_KEY)
        return None if text is None else ReplayRequest.model_validate_json(text)

    def save_replay(self, selection: ReplayRequest) -> None:
        self._write(REPLAY_KEY, selection.model_dump_json(indent=2))


def make_cycle_store(settings: Settings) -> CycleStore:
    """GCS when SKYCHECK_STORE=gcs and GCP_PROJECT is set; otherwise a local directory."""
    bucket = settings.bucket
    if settings.skycheck_store == "gcs" and settings.gcp_project and bucket:
        return GcsCycleStore(bucket)
    if settings.skycheck_store == "gcs":
        LOG.warning("SKYCHECK_STORE=gcs but GCP_PROJECT is unset; using the local store")
    return LocalCycleStore(settings.data_dir / "cache" / "cycles")
