"""Shared as-of features: observation timestamps proxy availability in IEM history.

The archive has no audited receipt timestamps. This is an explicit retrospective
assumption, not proof of historical publication-time availability. TAF history is
absent and is never fabricated. No feature reads an observation after issue_at.
"""

from __future__ import annotations

import math
from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from skycheck.contracts import StationObs
from skycheck.core import thresholds as th
from skycheck.core.rules import observation_hits, proximity_hits
from skycheck.ml.metar import parse_metar

FEATURE_VERSION = "weather-features.v1"
STATIONS: tuple[str, ...] = (
    "KBOW",
    "KGIF",
    "KISM",
    "KLAL",
    "KMLB",
    "KMCO",
    "KORL",
    "KTPA",
    "KTIX",
)
MAX_LEAD_MINUTES = 180
_LOCAL_TZ = ZoneInfo("America/New_York")
FEATURE_NAMES: tuple[str, ...] = (
    "lead_minutes",
    "visibility_mi",
    "visibility_less_than",
    "visibility_greater_than",
    "ceiling_ft",
    "sky_clear",
    "temp_c",
    "dewpoint_c",
    "dewpoint_spread_c",
    "wind_speed_kt",
    "wind_gust_kt",
    "wind_dir_sin",
    "wind_dir_cos",
    "pressure_inhg",
    "ts",
    "vcts",
    "cb_tcu",
    "observation_age_minutes",
    "hour_sin",
    "hour_cos",
    "month_sin",
    "month_cos",
    "visibility_change_60m",
    "ceiling_change_60m",
    "dewpoint_spread_change_60m",
    "pressure_change_60m",
    "visibility_change_180m",
    "ceiling_change_180m",
    "dewpoint_spread_change_180m",
    "pressure_change_180m",
    "ts_recent_60m",
    "ts_recent_180m",
    "cb_tcu_recent_180m",
    "neighbor_visibility_min_mi",
    "neighbor_ceiling_min_ft",
    "neighbor_wind_gust_max_kt",
    "neighbor_ts_any",
    "neighbor_available_count",
    "optional_sensor_available_count",
    *(f"station_{station}" for station in STATIONS),
)


class FeatureError(ValueError):
    """Unsupported request or unsafe source metadata."""


def utc(at: datetime) -> datetime:
    if not isinstance(at, datetime) or at.tzinfo is None or at.utcoffset() is None:
        raise FeatureError("weather timestamps must be timezone-aware")
    return at.astimezone(UTC)


def canonical_station(station: str) -> str:
    if not isinstance(station, str):
        raise FeatureError("station must be a corridor ICAO identifier")
    station = station.upper().strip()
    if len(station) == 3:
        station = f"K{station}"
    if station not in STATIONS:
        raise FeatureError("station is not in the supported corridor")
    return station


def _finite(value: float | int | None, *, label: str, nonnegative: bool = False) -> None:
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise FeatureError(f"{label} must be finite or missing")
    if nonnegative and value < 0:
        raise FeatureError(f"{label} must be nonnegative")


@dataclass(frozen=True)
class WeatherObservation:
    station: str
    observed_at: datetime
    visibility_mi: float | None = None
    visibility_less_than: bool = False
    visibility_greater_than: bool = False
    ceiling_ft: float | None = None
    sky_reported: bool = False
    present_weather: tuple[str, ...] = ()
    temp_c: float | None = None
    dewpoint_c: float | None = None
    wind_dir_deg: float | None = None
    wind_speed_kt: float | None = None
    wind_gust_kt: float | None = None
    pressure_inhg: float | None = None
    cb_tcu: bool = False
    reported_age_s: float | None = None
    unparsed_tokens: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "station", canonical_station(self.station))
        object.__setattr__(self, "observed_at", utc(self.observed_at))
        if not isinstance(self.sky_reported, bool) or not isinstance(self.cb_tcu, bool):
            raise FeatureError("sky/CB flags must be booleans")
        if not isinstance(self.visibility_less_than, bool) or not isinstance(
            self.visibility_greater_than, bool
        ):
            raise FeatureError("visibility bound flags must be booleans")
        if self.visibility_less_than and self.visibility_greater_than:
            raise FeatureError("visibility cannot have both lower and upper bounds")
        if (
            self.visibility_less_than or self.visibility_greater_than
        ) and self.visibility_mi is None:
            raise FeatureError("censored visibility requires its reported bound")
        if not isinstance(self.present_weather, tuple) or not all(
            isinstance(token, str) for token in self.present_weather
        ):
            raise FeatureError("weather codes must be an immutable tuple of strings")
        object.__setattr__(
            self, "present_weather", tuple(code.upper() for code in self.present_weather)
        )
        if not isinstance(self.unparsed_tokens, tuple) or not all(
            isinstance(token, str) for token in self.unparsed_tokens
        ):
            raise FeatureError("unparsed tokens must be an immutable tuple of strings")
        for name in ("visibility_mi", "ceiling_ft", "wind_speed_kt", "wind_gust_kt"):
            _finite(getattr(self, name), label=name, nonnegative=True)
        for name in ("temp_c", "dewpoint_c", "wind_dir_deg", "pressure_inhg", "reported_age_s"):
            _finite(getattr(self, name), label=name)
        if self.wind_dir_deg is not None and not 0 <= self.wind_dir_deg <= 360:
            raise FeatureError("wind direction must be between zero and 360 degrees")
        if self.pressure_inhg is not None and self.pressure_inhg <= 0:
            raise FeatureError("pressure must be positive")
        if self.visibility_less_than and self.visibility_mi == 0:
            raise FeatureError("visibility cannot be strictly below zero")

    @classmethod
    def from_raw(
        cls, raw: str, observed_at: datetime, station: str | None = None
    ) -> WeatherObservation:
        at = utc(observed_at)
        parsed = parse_metar(raw, at)
        expected = canonical_station(station) if station is not None else parsed.station
        if parsed.station != expected or parsed.observed_at != at:
            raise FeatureError("archive station/time disagrees with METAR station/time")
        return cls(
            station=parsed.station,
            observed_at=at,
            visibility_mi=parsed.visibility_sm,
            visibility_less_than=parsed.visibility_less_than,
            visibility_greater_than=parsed.visibility_greater_than,
            ceiling_ft=parsed.ceiling_ft,
            sky_reported=not parsed.ceiling_unknown,
            present_weather=parsed.weather,
            temp_c=parsed.temp_c,
            dewpoint_c=parsed.dewpoint_c,
            wind_dir_deg=parsed.wind_dir_deg,
            wind_speed_kt=parsed.wind_speed_kt,
            wind_gust_kt=parsed.wind_gust_kt,
            pressure_inhg=parsed.altimeter_inhg,
            cb_tcu=parsed.cb_tcu,
            unparsed_tokens=parsed.unparsed,
        )

    @classmethod
    def from_station_obs(cls, observation: StationObs) -> WeatherObservation:
        if observation.observed_at is None:
            raise FeatureError("station observation has no timestamp")
        at = utc(observation.observed_at)
        rich = (
            cls.from_raw(observation.raw_text, at, observation.icao)
            if observation.raw_text
            else None
        )
        if rich is not None and (
            rich.visibility_mi != observation.visibility_mi
            or rich.ceiling_ft != observation.ceiling_ft
            or rich.sky_reported != observation.sky_reported
        ):
            raise FeatureError("raw and structured METAR fields disagree")
        if rich is not None and sorted(code.upper() for code in rich.present_weather) != sorted(
            code.upper() for code in observation.present_weather
        ):
            raise FeatureError("raw and structured present weather disagree")
        return cls(
            station=observation.icao,
            observed_at=at,
            visibility_mi=None if observation.missing else observation.visibility_mi,
            visibility_less_than=rich.visibility_less_than
            if rich and not observation.missing
            else False,
            visibility_greater_than=rich.visibility_greater_than
            if rich and not observation.missing
            else False,
            ceiling_ft=observation.ceiling_ft,
            sky_reported=observation.sky_reported and not observation.missing,
            present_weather=tuple(observation.present_weather),
            temp_c=rich.temp_c if rich else None,
            dewpoint_c=rich.dewpoint_c if rich else None,
            wind_dir_deg=rich.wind_dir_deg if rich else None,
            wind_speed_kt=rich.wind_speed_kt if rich else None,
            wind_gust_kt=rich.wind_gust_kt if rich else None,
            pressure_inhg=rich.pressure_inhg if rich else None,
            cb_tcu=rich.cb_tcu if rich else False,
            reported_age_s=observation.age_s,
            unparsed_tokens=rich.unparsed_tokens if rich else (),
        )

    @property
    def has_ts(self) -> bool:
        return any("TS" in code and not code.startswith("VC") for code in self.present_weather)

    @property
    def has_vcts(self) -> bool:
        return any("TS" in code and code.startswith("VC") for code in self.present_weather)

    @property
    def has_storm(self) -> bool:
        return self.has_ts or self.has_vcts

    @property
    def dewpoint_spread_c(self) -> float | None:
        if self.temp_c is None or self.dewpoint_c is None:
            return None
        return self.temp_c - self.dewpoint_c

    def usable_at(self, at: datetime) -> bool:
        age = (utc(at) - self.observed_at).total_seconds()
        if self.reported_age_s is not None:
            if self.reported_age_s < -th.FUTURE_AGE_TOLERANCE_S:
                return False
            age = max(age, self.reported_age_s)
        return (
            0 <= age <= th.METAR_MAX_AGE.value * 60
            and self.visibility_mi is not None
            and self.sky_reported
            and not self.ambiguous_visibility
            and not self.unparsed_hazard_suspected
        )

    @property
    def ambiguous_visibility(self) -> bool:
        """The reported interval overlaps both sides of the unsafe visibility cutoff."""
        if self.visibility_mi is None:
            return True
        return (self.visibility_less_than and self.visibility_mi > th.VIS_MIN.value) or (
            self.visibility_greater_than and self.visibility_mi < th.VIS_MIN.value
        )

    @property
    def unparsed_hazard_suspected(self) -> bool:
        """Do not label clear when a hazard-like body token failed the canonical parser."""
        return any(
            marker in token.upper()
            for token in self.unparsed_tokens
            for marker in ("TS", "SM", "BKN", "OVC", "VV")
        )

    @property
    def visibility_for_rules(self) -> float | None:
        """Respect a strict upper bound at VIS_MIN without inventing a measured value.

        Features retain the original bound and flags. This one-ULP adjustment is
        only the representation of a known strict inequality for the shared rule.
        """
        if self.visibility_less_than and self.visibility_mi == th.VIS_MIN.value:
            return math.nextafter(self.visibility_mi, -math.inf)
        return self.visibility_mi


@dataclass(frozen=True)
class FeatureVector:
    station: str
    issue_at: datetime
    valid_at: datetime
    lead_minutes: float
    observed_at: datetime
    values: tuple[float, ...]
    source_times: tuple[datetime, ...]

    @property
    def features(self) -> tuple[float, ...]:
        return self.values


@dataclass(frozen=True)
class GroundTruth:
    label: int
    observed_at: datetime
    cause: str
    rule_ids: tuple[str, ...]


def _number(value: float | int | None) -> float:
    return math.nan if value is None else float(value)


def _difference(current: float | None, earlier: float | None) -> float:
    return math.nan if current is None or earlier is None else current - earlier


class FeatureBuilder:
    """As-of report indexes; each lookup is backward-only and freshness-bounded."""

    feature_names = FEATURE_NAMES

    def __init__(self, observations: Iterable[WeatherObservation]) -> None:
        indexed: dict[str, dict[datetime, WeatherObservation]] = defaultdict(dict)
        conflicts: set[tuple[str, datetime]] = set()
        self.duplicate_count = 0
        self.conflicting_count = 0
        for observation in observations:
            key = observation.station, observation.observed_at
            previous = indexed[observation.station].get(observation.observed_at)
            if previous is not None:
                if previous == observation and key not in conflicts:
                    self.duplicate_count += 1
                else:
                    if key not in conflicts:
                        self.conflicting_count += 1
                    conflicts.add(key)
                continue
            indexed[observation.station][observation.observed_at] = observation
        for station, at in conflicts:
            # Conflict is an unknown barrier, never permission to reuse an older clear report.
            indexed[station][at] = WeatherObservation(station=station, observed_at=at)
        self._observations = {
            station: tuple(sorted(rows.values(), key=lambda row: row.observed_at))
            for station, rows in indexed.items()
        }
        self._times = {
            station: tuple(row.observed_at for row in rows)
            for station, rows in self._observations.items()
        }
        self._truth_cache: dict[tuple[str, datetime], GroundTruth | None] = {}

    @property
    def observations(self) -> tuple[WeatherObservation, ...]:
        return tuple(
            row for station in sorted(self._observations) for row in self._observations[station]
        )

    def observation_at(self, station: str, at: datetime) -> WeatherObservation | None:
        station, at = canonical_station(station), utc(at)
        rows, times = self._observations.get(station, ()), self._times.get(station, ())
        index = bisect_right(times, at) - 1
        if index < 0:
            return None
        row = rows[index]
        return row if row.usable_at(at) else None

    def label_at(self, station: str, at: datetime) -> GroundTruth | None:
        observation = self.observation_at(station, at)
        if observation is None:
            return None
        key = observation.station, observation.observed_at
        if key not in self._truth_cache:
            typed = StationObs(
                icao=observation.station,
                missing=False,
                observed_at=observation.observed_at,
                visibility_mi=observation.visibility_for_rules,
                ceiling_ft=int(observation.ceiling_ft)
                if observation.ceiling_ft is not None
                else None,
                sky_reported=observation.sky_reported,
                present_weather=list(observation.present_weather),
            )
            hits = observation_hits(typed)
            if observation.has_storm:
                hits.extend(proximity_hits(0.0, checked=True))
            if any(hit.rule_id == "NO_DATA" for hit in hits):
                self._truth_cache[key] = None
            else:
                dangerous = tuple(sorted(hit.rule_id for hit in hits if hit.color == "red"))
                cause = "none"
                for rule, label in (
                    ("TS_WITHIN_20", "thunderstorm"),
                    ("VIS_LT_3", "low_visibility"),
                    ("CEIL_LT_1000", "low_ceiling"),
                ):
                    if rule in dangerous:
                        cause = label
                        break
                self._truth_cache[key] = GroundTruth(
                    label=int(bool(dangerous)),
                    observed_at=observation.observed_at,
                    cause=cause,
                    rule_ids=dangerous,
                )
        return self._truth_cache[key]

    def _window(
        self, station: str, issue_at: datetime, minutes: int
    ) -> tuple[WeatherObservation, ...]:
        times = self._times.get(station, ())
        rows = self._observations.get(station, ())
        start = bisect_left(times, issue_at - timedelta(minutes=minutes))
        end = bisect_right(times, issue_at)
        return rows[start:end]

    def build(self, station: str, issue_at: datetime, lead_minutes: float) -> FeatureVector | None:
        station, issue_at = canonical_station(station), utc(issue_at)
        if (
            isinstance(lead_minutes, bool)
            or not isinstance(lead_minutes, int | float)
            or not math.isfinite(lead_minutes)
        ):
            raise FeatureError("forecast lead must be finite numeric minutes")
        if not 0 <= lead_minutes <= MAX_LEAD_MINUTES:
            raise FeatureError("forecast lead is outside zero to three hours")
        current = self.observation_at(station, issue_at)
        if current is None:
            return None
        local = issue_at.astimezone(_LOCAL_TZ)
        hour_angle = math.tau * (local.hour + local.minute / 60) / 24
        month_angle = math.tau * (local.month - 1) / 12
        wind_angle = (
            math.radians(current.wind_dir_deg) if current.wind_dir_deg is not None else None
        )
        values = [
            float(lead_minutes),
            _number(current.visibility_mi),
            float(current.visibility_less_than),
            float(current.visibility_greater_than),
            _number(current.ceiling_ft),
            float(current.ceiling_ft is None),
            _number(current.temp_c),
            _number(current.dewpoint_c),
            _number(current.dewpoint_spread_c),
            _number(current.wind_speed_kt),
            _number(current.wind_gust_kt),
            math.sin(wind_angle) if wind_angle is not None else math.nan,
            math.cos(wind_angle) if wind_angle is not None else math.nan,
            _number(current.pressure_inhg),
            float(current.has_ts),
            float(current.has_vcts),
            float(current.cb_tcu),
            (issue_at - current.observed_at).total_seconds() / 60,
            math.sin(hour_angle),
            math.cos(hour_angle),
            math.sin(month_angle),
            math.cos(month_angle),
        ]
        used: set[datetime] = {current.observed_at}
        for minutes in (60, 180):
            earlier = self.observation_at(station, issue_at - timedelta(minutes=minutes))
            if earlier is not None:
                used.add(earlier.observed_at)
            values.extend(
                [
                    _difference(current.visibility_mi, earlier.visibility_mi if earlier else None),
                    _difference(current.ceiling_ft, earlier.ceiling_ft if earlier else None),
                    _difference(
                        current.dewpoint_spread_c, earlier.dewpoint_spread_c if earlier else None
                    ),
                    _difference(current.pressure_inhg, earlier.pressure_inhg if earlier else None),
                ]
            )
        recent60 = self._window(station, issue_at, 60)
        recent180 = self._window(station, issue_at, 180)
        used.update(row.observed_at for row in recent180)
        values.extend(
            [
                float(any(row.has_storm for row in recent60)),
                float(any(row.has_storm for row in recent180)),
                float(any(row.cb_tcu for row in recent180)),
            ]
        )
        neighbors = [
            row
            for neighbor in STATIONS
            if neighbor != station
            if (row := self.observation_at(neighbor, issue_at)) is not None
        ]
        used.update(row.observed_at for row in neighbors)
        for attribute, reducer in (
            ("visibility_mi", min),
            ("ceiling_ft", min),
            ("wind_gust_kt", max),
        ):
            candidates = [
                value for row in neighbors if (value := getattr(row, attribute)) is not None
            ]
            values.append(float(reducer(candidates)) if candidates else math.nan)
        optional = (
            current.temp_c,
            current.dewpoint_c,
            current.wind_dir_deg,
            current.wind_speed_kt,
            current.wind_gust_kt,
            current.pressure_inhg,
        )
        values.extend(
            [
                float(any(row.has_storm for row in neighbors)) if neighbors else math.nan,
                float(len(neighbors)),
                float(sum(value is not None for value in optional)),
                *(float(station == supported) for supported in STATIONS),
            ]
        )
        if len(values) != len(FEATURE_NAMES):
            raise FeatureError("feature schema has an inconsistent length")
        return FeatureVector(
            station=station,
            issue_at=issue_at,
            valid_at=issue_at + timedelta(minutes=lead_minutes),
            lead_minutes=lead_minutes,
            observed_at=current.observed_at,
            values=tuple(values),
            source_times=tuple(sorted(used)),
        )
