"""Where recordings live: a local directory or `gs://bucket/prefix`.

Layout (shared by the recorder and ReplaySource):
    <root>/YYYY-MM-DD/<feed>/<HHMMSS>Z.json.gz
Each file is gzip'd JSON of `RawFetch.to_json()`: raw payload plus fetch metadata.
"""

from __future__ import annotations

import gzip
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol, cast, get_args

from skycheck.contracts import FeedName
from skycheck.ingest.raw import RawFetch


class Storage(Protocol):
    def write(self, key: str, data: bytes) -> str:
        """Store bytes under `key`; returns a human-readable location."""
        ...

    def read(self, key: str) -> bytes: ...

    def list(self, prefix: str) -> list[str]:
        """All keys starting with `prefix`, sorted."""
        ...


class LocalStorage:
    def __init__(self, root: Path) -> None:
        self.root = root

    def write(self, key: str, data: bytes) -> str:
        path = self.root / key
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_bytes(data)
        os.replace(tmp, path)  # atomic: replay never sees a half-written file
        return str(path)

    def read(self, key: str) -> bytes:
        return (self.root / key).read_bytes()

    def list(self, prefix: str) -> list[str]:
        base = self.root / prefix
        if not base.exists():
            return []
        if base.is_file():
            return [prefix]
        return sorted(
            p.relative_to(self.root).as_posix()
            for p in base.rglob("*")
            if p.is_file() and not p.name.endswith(".tmp")
        )


class GcsStorage:
    def __init__(self, bucket: str, prefix: str = "") -> None:
        from google.cloud import storage  # lazy: not needed for local runs

        self._bucket = storage.Client().bucket(bucket)
        self._bucket_name = bucket
        self._prefix = prefix.strip("/")

    def _full(self, key: str) -> str:
        return f"{self._prefix}/{key}" if self._prefix else key

    def write(self, key: str, data: bytes) -> str:
        self._bucket.blob(self._full(key)).upload_from_string(data, content_type="application/gzip")
        return f"gs://{self._bucket_name}/{self._full(key)}"

    def read(self, key: str) -> bytes:
        return bytes(self._bucket.blob(self._full(key)).download_as_bytes())

    def list(self, prefix: str) -> list[str]:
        strip = f"{self._prefix}/" if self._prefix else ""
        names = (
            b.name for b in self._bucket.client.list_blobs(self._bucket, prefix=self._full(prefix))
        )
        return sorted(n[len(strip) :] for n in names)


def open_storage(location: str | Path) -> Storage:
    text = str(location)
    if text.startswith("gs://"):
        bucket, _, prefix = text[len("gs://") :].partition("/")
        if not bucket:
            raise ValueError(f"bad GCS location: {text!r}")
        return GcsStorage(bucket, prefix)
    return LocalStorage(Path(text))


def key_for(feed: FeedName, at: datetime) -> str:
    at = at.astimezone(UTC)
    return f"{at:%Y-%m-%d}/{feed}/{at:%H%M%S}Z.json.gz"


def parse_key(key: str) -> tuple[str, FeedName, datetime] | None:
    """`2026-11-26/metar/073000Z.json.gz` -> (date, feed, time); None if it is not a recording."""
    parts = key.split("/")
    if len(parts) < 3 or not parts[-1].endswith("Z.json.gz"):
        return None
    date, feed, name = parts[-3], parts[-2], parts[-1]
    try:
        t = datetime.strptime(f"{date} {name[:6]}", "%Y-%m-%d %H%M%S").replace(tzinfo=UTC)
    except ValueError:
        return None
    if feed not in get_args(FeedName):
        return None
    return date, cast(FeedName, feed), t


def encode(raw: RawFetch) -> bytes:
    body = json.dumps(raw.to_json(), ensure_ascii=False, separators=(",", ":")).encode()
    return gzip.compress(body, mtime=0)  # mtime=0: identical input -> identical bytes


def decode(data: bytes) -> RawFetch:
    obj: dict[str, Any] = json.loads(gzip.decompress(data))
    return RawFetch.from_json(obj)
