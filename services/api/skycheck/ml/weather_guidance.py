"""NOAA LAMP guidance as optional, strictly as-of model features.

IEM stores LAV cycle timestamps with minutes truncated (the actual bulletin's
nominal cycle is HH:30). We assume availability at stored runtime + 90 minutes:
30 minutes restored plus a 60-minute allowance. This is a retrospective policy,
not audited publication/receipt evidence. Forecast validity may follow issue
time; its cycle's assumed availability must never do so.
"""

from __future__ import annotations

import csv
import hashlib
import json
import math
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from skycheck.ml.weather_features import (
    FEATURE_NAMES,
    FeatureBuilder,
    FeatureError,
    FeatureVector,
    WeatherObservation,
    canonical_station,
    utc,
)

GUIDANCE_FEATURE_VERSION = "weather-features.lamp.v1"
ASSUMED_AVAILABILITY_MINUTES = 90
MAX_CYCLE_AGE_MINUTES = 8 * 60
MAX_BRACKET_MINUTES = 60
_FIELDS = ("cig_category", "vis_category", "lightning_probability", "convection_probability")
GUIDANCE_EXTRA_FEATURE_NAMES = (
    "guidance_available",
    "guidance_age_minutes",
    "guidance_lower_offset_minutes",
    "guidance_upper_offset_minutes",
    *(f"guidance_{side}_{field}" for side in ("lower", "upper") for field in _FIELDS),
)
GUIDANCE_FEATURE_NAMES = (*FEATURE_NAMES, *GUIDANCE_EXTRA_FEATURE_NAMES)


def _timestamp(value: object) -> datetime:
    if isinstance(value, datetime):
        return utc(value)
    if not isinstance(value, str):
        raise FeatureError("guidance timestamp must be an IEM UTC timestamp")
    result = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    # IEM explicitly documents archive runtime/ftime in UTC, without an offset.
    return result.replace(tzinfo=UTC) if result.tzinfo is None else utc(result)


def _encoded(value: object, maximum: int, *, percent: bool = False) -> float | None:
    if value is None or (isinstance(value, str) and value.strip().upper() in {"", "M", "NG"}):
        return None
    if isinstance(value, bool) or not isinstance(value, str | int | float):
        raise FeatureError("guidance encoding must be numeric or explicitly missing")
    try:
        number = float(value)
    except ValueError as error:
        raise FeatureError("invalid guidance encoding") from error
    if not math.isfinite(number):
        raise FeatureError("guidance values must be finite")
    # LAV numerical products use 999 (and some categorical fields 99) as missing.
    # 99 is a valid 99% probability and must not be discarded for percent fields.
    if number == 999 or (number == 99 and not percent):
        return None
    minimum = 0 if percent else 1
    if number != int(number) or not minimum <= number <= maximum:
        raise FeatureError("guidance encoding outside its NOAA category/probability range")
    return number / 100 if percent else number


@dataclass(frozen=True)
class GuidanceForecast:
    station: str
    runtime: datetime
    valid_at: datetime
    cig_category: float | None = None
    vis_category: float | None = None
    lightning_probability: float | None = None
    convection_probability: float | None = None

    def __post_init__(self) -> None:
        if canonical_station(self.station) != self.station:
            raise FeatureError("guidance station must be canonical ICAO")
        utc(self.runtime)
        utc(self.valid_at)
        if self.runtime.utcoffset() != timedelta(0) or self.valid_at.utcoffset() != timedelta(0):
            raise FeatureError("guidance times must be UTC")
        if self.runtime.minute or self.runtime.second or self.runtime.microsecond:
            raise FeatureError("IEM LAV runtime must be an hour-aligned stored cycle")
        duration = (self.valid_at - self.runtime).total_seconds() / 3600
        if duration != int(duration) or not 1 <= duration <= 38:
            raise FeatureError("LAV target must be an hourly projection from one through 38 hours")
        for field, maximum in (("cig_category", 8), ("vis_category", 7)):
            value = getattr(self, field)
            if value is not None and _encoded(value, maximum) != value:
                raise FeatureError("invalid guidance category")
        for field in ("lightning_probability", "convection_probability"):
            value = getattr(self, field)
            if value is not None and (
                isinstance(value, bool)
                or not isinstance(value, int | float)
                or not math.isfinite(value)
                or not 0 <= value <= 1
            ):
                raise FeatureError("guidance probability must be finite within zero to one")

    @property
    def available_at(self) -> datetime:
        return self.runtime + timedelta(minutes=ASSUMED_AVAILABILITY_MINUTES)

    @property
    def usable(self) -> bool:
        return any(getattr(self, name) is not None for name in _FIELDS)


def parse_guidance_record(row: Mapping[str, object]) -> GuidanceForecast:
    """Parse raw IEM encodings; never interpret category 8 as 800 feet."""
    if row.get("model") != "LAV":
        raise FeatureError("only NOAA LAV guidance is supported")
    station = row.get("station")
    if not isinstance(station, str):
        raise FeatureError("guidance station is required")
    return GuidanceForecast(
        station=canonical_station(station),
        runtime=_timestamp(row.get("runtime")),
        valid_at=_timestamp(row.get("ftime")),
        cig_category=_encoded(row.get("cig"), 8),
        vis_category=_encoded(row.get("vis"), 7),
        lightning_probability=_encoded(row.get("lp1"), 100, percent=True),
        convection_probability=_encoded(row.get("cp1"), 100, percent=True),
    )


@dataclass(frozen=True)
class GuidanceHistory:
    records: tuple[GuidanceForecast, ...]
    quality: dict[str, int]
    input_sha256: str


def _paths(paths: str | Path | Iterable[str | Path]) -> tuple[Path, ...]:
    entries = (paths,) if isinstance(paths, str | Path) else tuple(paths)
    return tuple(sorted((Path(path) for path in entries), key=lambda path: path.name))


def guidance_hash(paths: str | Path | Iterable[str | Path]) -> str:
    """Hash a sorted manifest of exact file hashes and basenames, independent of directory."""
    manifest = []
    for path in _paths(paths):
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            while chunk := stream.read(1024 * 1024):
                digest.update(chunk)
        manifest.append((path.name, digest.hexdigest()))
    return hashlib.sha256(json.dumps(manifest, separators=(",", ":")).encode()).hexdigest()


def load_guidance(paths: str | Path | Iterable[str | Path]) -> GuidanceHistory:
    files = _paths(paths)
    records: list[GuidanceForecast] = []
    quality: Counter[str] = Counter()
    for path in files:
        with path.open(encoding="utf-8", newline="") as stream:
            if path.suffix.lower() == ".json":
                payload: Any = json.load(stream)
                rows = payload.get("data") if isinstance(payload, dict) else payload
                if not isinstance(rows, list):
                    raise FeatureError("guidance JSON must be rows or an IEM data table")
            else:
                reader = csv.DictReader(stream)
                if not {"station", "model", "runtime", "ftime"} <= set(reader.fieldnames or ()):
                    raise FeatureError("guidance CSV lacks required archive columns")
                rows = reader
            for row in rows:
                quality["input_rows"] += 1
                if not isinstance(row, dict):
                    raise FeatureError("guidance row must be an object")
                try:
                    record = parse_guidance_record(row)
                except (ValueError, TypeError):
                    quality["invalid_rows"] += 1
                    # A malformed but timed row is an unknown barrier, not a
                    # reason to revive an earlier forecast for the same target.
                    record = GuidanceForecast(
                        station=canonical_station(str(row.get("station", ""))),
                        runtime=_timestamp(row.get("runtime")),
                        valid_at=_timestamp(row.get("ftime")),
                    )
                records.append(record)
                quality["usable_rows" if record.usable else "unknown_rows"] += 1
    return GuidanceHistory(tuple(records), dict(quality), guidance_hash(files))


@dataclass(frozen=True)
class GuidanceBracket:
    lower: GuidanceForecast
    upper: GuidanceForecast

    @property
    def available_at(self) -> datetime:
        return self.lower.available_at


class GuidanceIndex:
    """Use the latest available cycle only, with explicit unknown barriers."""

    def __init__(self, records: Iterable[GuidanceForecast]) -> None:
        grouped: dict[str, dict[datetime, dict[datetime, GuidanceForecast]]] = defaultdict(
            lambda: defaultdict(dict)
        )
        conflicts: set[tuple[str, datetime, datetime]] = set()
        self.duplicate_count = 0
        self.conflicting_count = 0
        for row in records:
            key = row.station, row.runtime, row.valid_at
            targets = grouped[row.station][row.runtime]
            previous = targets.get(row.valid_at)
            if previous is not None:
                if previous == row and key not in conflicts:
                    self.duplicate_count += 1
                else:
                    if key not in conflicts:
                        self.conflicting_count += 1
                    conflicts.add(key)
                continue
            targets[row.valid_at] = row
        for station, runtime, valid in conflicts:
            grouped[station][runtime][valid] = GuidanceForecast(station, runtime, valid)
        self._rows = dict(grouped)
        self._cycles = {station: tuple(sorted(cycles)) for station, cycles in grouped.items()}
        self._targets = {
            (station, runtime): tuple(sorted(targets))
            for station, cycles in grouped.items()
            for runtime, targets in cycles.items()
        }

    def bracket(
        self, station: str, issue_at: datetime, valid_at: datetime
    ) -> GuidanceBracket | None:
        station, issue_at, valid_at = canonical_station(station), utc(issue_at), utc(valid_at)
        if not 0 <= (valid_at - issue_at).total_seconds() <= 180 * 60:
            raise FeatureError("guidance ETA must be between issue time and three hours")
        cycles = self._cycles.get(station, ())
        latest = (
            bisect_right(cycles, issue_at - timedelta(minutes=ASSUMED_AVAILABILITY_MINUTES)) - 1
        )
        if latest < 0:
            return None
        runtime = cycles[latest]
        if (issue_at - runtime).total_seconds() > MAX_CYCLE_AGE_MINUTES * 60:
            return None
        times = self._targets[station, runtime]
        upper_index = bisect_left(times, valid_at)
        lower_index = bisect_right(times, valid_at) - 1
        if lower_index < 0 or upper_index >= len(times):
            return None
        lower = self._rows[station][runtime][times[lower_index]]
        upper = self._rows[station][runtime][times[upper_index]]
        if (
            not lower.usable
            or not upper.usable
            or (upper.valid_at - lower.valid_at).total_seconds() > MAX_BRACKET_MINUTES * 60
            or (valid_at - lower.valid_at).total_seconds() > MAX_BRACKET_MINUTES * 60
            or (upper.valid_at - valid_at).total_seconds() > MAX_BRACKET_MINUTES * 60
        ):
            return None
        return GuidanceBracket(lower, upper)


class GuidedFeatureBuilder(FeatureBuilder):
    """Optional LAMP inputs appended without modifying the observed-weather features."""

    feature_names = GUIDANCE_FEATURE_NAMES
    feature_version = GUIDANCE_FEATURE_VERSION

    def __init__(self, observations: Iterable[WeatherObservation], guidance: GuidanceIndex) -> None:
        super().__init__(observations)
        self.guidance = guidance

    def build(self, station: str, issue_at: datetime, lead_minutes: float) -> FeatureVector | None:
        base = super().build(station, issue_at, lead_minutes)
        if base is None:
            return None
        bracket = self.guidance.bracket(base.station, base.issue_at, base.valid_at)
        if bracket is None:
            extras = (0.0, *((math.nan,) * (len(GUIDANCE_EXTRA_FEATURE_NAMES) - 1)))
            return replace(base, values=(*base.values, *extras))
        lower, upper = bracket.lower, bracket.upper
        extras = (
            1.0,
            (base.issue_at - lower.runtime).total_seconds() / 60,
            (base.valid_at - lower.valid_at).total_seconds() / 60,
            (upper.valid_at - base.valid_at).total_seconds() / 60,
            *(
                math.nan if (value := getattr(row, field)) is None else float(value)
                for row in (lower, upper)
                for field in _FIELDS
            ),
        )
        return replace(
            base,
            values=(*base.values, *extras),
            source_times=tuple(sorted({*base.source_times, bracket.available_at})),
        )
