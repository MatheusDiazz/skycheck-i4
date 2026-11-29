"""IEM normalization and leakage-safe station forecast examples.

Features read only reports at/before issue time. A target uses the latest report
at/before validity, at most METAR_MAX_AGE old. Unknown targets are excluded and
counted, never assigned zero. Partitioning must purge future label overlap.
"""

from __future__ import annotations

import csv
import hashlib
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from skycheck.ml.metar import MetarParseError
from skycheck.ml.weather_features import (
    MAX_LEAD_MINUTES,
    FeatureBuilder,
    FeatureError,
    WeatherObservation,
    canonical_station,
)


@dataclass(frozen=True)
class History:
    observations: tuple[WeatherObservation, ...]
    quality: dict[str, int]
    input_sha256: str

    @property
    def start_at(self) -> datetime | None:
        return min((row.observed_at for row in self.observations), default=None)

    @property
    def end_at(self) -> datetime | None:
        return max((row.observed_at for row in self.observations), default=None)


@dataclass(frozen=True)
class ForecastExample:
    station: str
    issue_at: datetime
    valid_at: datetime
    target_observed_at: datetime
    features: tuple[float, ...]
    label: int
    persistence: int
    cause: str
    source_max_at: datetime

    @property
    def lead_minutes(self) -> int:
        return int((self.valid_at - self.issue_at).total_seconds() / 60)


def cohort_hash(rows: tuple[ForecastExample, ...]) -> str:
    """Bind scored identities and labels independently of feature/forecast changes."""
    digest = hashlib.sha256()
    for row in rows:
        digest.update(
            (
                f"{row.station}|{row.issue_at.isoformat()}|{row.valid_at.isoformat()}|"
                f"{row.target_observed_at.isoformat()}|{row.label}\n"
            ).encode()
        )
    return digest.hexdigest()


@dataclass(frozen=True)
class ForecastDataset:
    examples: tuple[ForecastExample, ...]
    feature_names: tuple[str, ...]
    quality: dict[str, int]
    input_sha256: str
    coverage: dict[str, dict[str, int]] = field(default_factory=dict)


def _archive_time(text: str) -> datetime:
    parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    # IEM documents `valid` as UTC even when no offset is printed.
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def load_history(path: Path | str) -> History:
    """Malformed timed reports remain explicit unknown barriers, not dropped gaps."""
    path = Path(path)
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    observations: list[WeatherObservation] = []
    quality: Counter[str] = Counter()
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        if not {"station", "valid", "metar"} <= set(reader.fieldnames or []):
            raise ValueError("IEM CSV requires station, valid and metar columns")
        for record in reader:
            quality["input_rows"] += 1
            try:
                station = canonical_station(record.get("station") or "")
            except FeatureError:
                quality["unsupported_station_rows"] += 1
                continue
            try:
                at = _archive_time(record.get("valid") or "")
            except ValueError:
                quality["invalid_time_rows"] += 1
                continue
            try:
                observation = WeatherObservation.from_raw(record.get("metar") or "", at, station)
            except (FeatureError, MetarParseError, ValueError, OverflowError):
                observation = WeatherObservation(station=station, observed_at=at)
                quality["invalid_report_rows"] += 1
            else:
                quality["parsed_rows"] += 1
                if observation.unparsed_tokens:
                    quality["reports_with_unparsed_tokens"] += 1
                    quality["unparsed_token_count"] += len(observation.unparsed_tokens)
                if observation.ambiguous_visibility:
                    quality["ambiguous_visibility_rows"] += 1
                if observation.unparsed_hazard_suspected:
                    quality["unparsed_hazard_rows"] += 1
                if not observation.usable_at(at):
                    quality["incomplete_report_rows"] += 1
            observations.append(observation)
    builder = FeatureBuilder(observations)
    normalized = builder.observations
    quality["identical_duplicates"] = builder.duplicate_count
    quality["conflicting_timestamps"] = builder.conflicting_count
    quality["normalized_rows"] = len(normalized)
    return History(normalized, dict(sorted(quality.items())), digest.hexdigest())


def build_dataset(
    history: History,
    leads_minutes: tuple[int, ...] = (0, 60, 120, 180),
    sample_minutes: int = 60,
    *,
    feature_builder: FeatureBuilder | None = None,
) -> ForecastDataset:
    """Use a deterministic UTC station grid, backward-only lookups and known labels."""
    if (
        isinstance(sample_minutes, bool)
        or not isinstance(sample_minutes, int)
        or sample_minutes <= 0
    ):
        raise ValueError("sample_minutes must be a positive integer")
    if not leads_minutes or any(
        isinstance(lead, bool) or not isinstance(lead, int) or not 0 <= lead <= MAX_LEAD_MINUTES
        for lead in leads_minutes
    ):
        raise ValueError("lead times must be integer minutes from zero through 180")
    leads = sorted(set(leads_minutes))
    builder = (
        feature_builder if feature_builder is not None else FeatureBuilder(history.observations)
    )
    quality: Counter[str] = Counter(history.quality)
    examples: list[ForecastExample] = []
    coverage: dict[str, Counter[str]] = {}
    by_station: dict[str, list[WeatherObservation]] = {}
    for observation in builder.observations:
        by_station.setdefault(observation.station, []).append(observation)
    step = timedelta(minutes=sample_minutes)
    for station, observations in sorted(by_station.items()):
        first, last = observations[0].observed_at, observations[-1].observed_at
        seconds = sample_minutes * 60
        epoch = int(first.timestamp())
        issue_at = datetime.fromtimestamp(-(-epoch // seconds) * seconds, tz=UTC)
        while issue_at <= last:
            cohorts = {
                lead: coverage.setdefault(f"{issue_at.date()}|{lead}|{station}", Counter())
                for lead in leads
            }
            for counts in cohorts.values():
                counts["candidate_issues"] += 1
            current = builder.label_at(station, issue_at)
            if current is None:
                quality["excluded_unknown_current"] += len(leads)
                for counts in cohorts.values():
                    counts["unknown_current"] += 1
                issue_at += step
                continue
            vector = builder.build(station, issue_at, 0)
            if vector is None:
                quality["excluded_unknown_features"] += len(leads)
                for counts in cohorts.values():
                    counts["unknown_features"] += 1
                issue_at += step
                continue
            for lead in leads:
                quality["candidate_examples"] += 1
                valid_at = issue_at + timedelta(minutes=lead)
                if valid_at > last:
                    quality["excluded_after_station_archive"] += 1
                    cohorts[lead]["after_station_archive"] += 1
                    continue
                target = builder.label_at(station, valid_at)
                if target is None:
                    quality["excluded_unknown_target"] += 1
                    cohorts[lead]["unknown_target"] += 1
                    continue
                if lead > 0 and target.observed_at <= issue_at:
                    # A carried-forward input is not an independently observed
                    # future outcome. Count/exclude it instead of flattering persistence.
                    quality["excluded_no_new_future_measurement"] += 1
                    cohorts[lead]["no_new_future_measurement"] += 1
                    continue
                cohorts[lead]["known_before_partition_filters"] += 1
                # External guidance must be rebuilt for the requested ETA,
                # unlike the legacy observation-only features.
                target_vector = (
                    builder.build(station, issue_at, lead)
                    if feature_builder is not None
                    else vector
                )
                if target_vector is None:
                    quality["excluded_unknown_features"] += 1
                    cohorts[lead]["unknown_features"] += 1
                    continue
                examples.append(
                    ForecastExample(
                        station=station,
                        issue_at=issue_at,
                        valid_at=valid_at,
                        target_observed_at=target.observed_at,
                        features=(float(lead), *target_vector.values[1:]),
                        label=target.label,
                        persistence=current.label,
                        cause=target.cause,
                        source_max_at=max(target_vector.source_times),
                    )
                )
            issue_at += step
    examples.sort(key=lambda row: (row.issue_at, row.station, row.lead_minutes))
    quality["examples"] = len(examples)
    quality["positive_examples"] = sum(row.label for row in examples)
    return ForecastDataset(
        tuple(examples),
        tuple(builder.feature_names),
        dict(sorted(quality.items())),
        history.input_sha256,
        {key: dict(value) for key, value in sorted(coverage.items())},
    )
