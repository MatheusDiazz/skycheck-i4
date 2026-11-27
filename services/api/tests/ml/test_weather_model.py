"""weather_model.py: loads the committed artifact, deterministic, fails loudly, conservative."""

from __future__ import annotations

import csv
import re
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from skycheck.contracts import Fact
from skycheck.core import fact_ids
from skycheck.ml.weather_features import WxObs, obs_from_metar_text
from skycheck.ml.weather_model import (
    DEFAULT_ARTIFACT,
    SegmentPrediction,
    WeatherModel,
    WeatherModelError,
)

REPO_ROOT = Path(__file__).resolve().parents[4]
FIXTURE = REPO_ROOT / "data" / "fixtures" / "demo-day" / "metar.csv"
T1730 = datetime(2026, 6, 18, 17, 30, tzinfo=UTC)


@pytest.fixture(scope="module")
def model() -> WeatherModel:
    return WeatherModel.load()


@pytest.fixture(scope="module")
def demo_obs() -> list[WxObs]:
    out = []
    with FIXTURE.open() as f:
        for r in csv.DictReader(f):
            ref = datetime.strptime(r["valid"], "%Y-%m-%d %H:%M").replace(tzinfo=UTC)
            out.append(obs_from_metar_text(r["metar"], ref, station="K" + r["station"]))
    return out


def test_artifact_is_committed_small_and_versioned(model: WeatherModel) -> None:
    files = list(DEFAULT_ARTIFACT.parent.glob("weather-v1*"))
    assert sum(f.stat().st_size for f in files) < 5_000_000
    assert model.version == "v1" and model.source == "SkyCheck weather model v1"
    assert model.meta["operating_threshold"]["name"] == "P_BELOW_YELLOW"
    assert len(model.meta["data"]["sha256"]) == 64


def test_known_values_on_demo_day(model: WeatherModel, demo_obs: list[WxObs]) -> None:
    """Pinned outputs on the demo-day fixture (2026-06-18, a TEST-split day; not tuned)."""
    cases = [
        ((17, 30), 60, 0.025136291980743408),
        ((18, 30), 0, 0.9464127421379089),
        ((18, 0), 180, 0.14198251068592072),
    ]
    for (hh, mm), lead, expected in cases:
        t = datetime(2026, 6, 18, hh, mm, tzinfo=UTC)
        p = model.predict(demo_obs, "KLAL", t, lead)
        assert p.p_below_limits == pytest.approx(expected, abs=1e-6)
        assert p.model_version == "v1"
    # The 18:30Z special (+TSRA 2SM) is a nowcast positive above the red cut.
    now = model.predict(demo_obs, "KLAL", datetime(2026, 6, 18, 18, 30, tzinfo=UTC), 0)
    assert now.p_below_limits > 0.6


def test_deterministic_and_order_independent(model: WeatherModel, demo_obs: list[WxObs]) -> None:
    a = model.predict(demo_obs, "KLAL", T1730, 90)
    b = model.predict(list(reversed(demo_obs)), "KLAL", T1730, 90)
    c = WeatherModel.load().predict(demo_obs, "KLAL", T1730, 90)
    assert a == b == c


def test_observations_after_issue_time_are_ignored(
    model: WeatherModel, demo_obs: list[WxObs]
) -> None:
    before = [o for o in demo_obs if o.observed_at <= T1730]
    assert model.predict(before, "KLAL", T1730, 60) == model.predict(demo_obs, "KLAL", T1730, 60)


def test_between_leads_takes_the_max_of_the_bracket(
    model: WeatherModel, demo_obs: list[WxObs]
) -> None:
    t = datetime(2026, 6, 18, 18, 30, tzinfo=UTC)
    p60 = model.predict(demo_obs, "KLAL", t, 60).p_below_limits
    p120 = model.predict(demo_obs, "KLAL", t, 120).p_below_limits
    assert model.predict(demo_obs, "KLAL", t, 90).p_below_limits == max(p60, p120)


def test_segment_is_max_over_stations(model: WeatherModel, demo_obs: list[WxObs]) -> None:
    t = datetime(2026, 6, 18, 18, 0, tzinfo=UTC)
    seg = model.predict_segment(demo_obs, ["KLAL", "KGIF", "KBOW"], t, 60)
    singles = [model.predict(demo_obs, s, t, 60) for s in ("KLAL", "KGIF", "KBOW")]
    assert seg.p_below_limits == max(p.p_below_limits for p in singles)
    worst = max(singles, key=lambda p: p.p_below_limits)
    assert seg.worst_station == worst.station and seg.cause == worst.cause
    assert seg.cause in ("thunderstorm", "visibility", "ceiling")


@pytest.mark.parametrize("lead", [-1, 181, float("nan"), float("inf")])
def test_lead_out_of_range_raises(model: WeatherModel, demo_obs: list[WxObs], lead: float) -> None:
    with pytest.raises(WeatherModelError):
        model.predict(demo_obs, "KLAL", T1730, lead)


def test_unknown_station_or_stale_history_raises(
    model: WeatherModel, demo_obs: list[WxObs]
) -> None:
    with pytest.raises(WeatherModelError):
        model.predict(demo_obs, "KXYZ", T1730, 0)
    with pytest.raises(WeatherModelError):  # nothing within METAR_MAX_AGE
        model.predict(demo_obs, "KLAL", T1730 + timedelta(days=2), 0)
    with pytest.raises(WeatherModelError):  # one station of the segment missing -> no value
        model.predict_segment(
            [o for o in demo_obs if o.station != "KBOW"], ["KLAL", "KBOW"], T1730, 0
        )
    with pytest.raises(WeatherModelError):
        model.predict(demo_obs, "KLAL", T1730.replace(tzinfo=None), 0)
    with pytest.raises(WeatherModelError):
        model.predict_segment(demo_obs, [], T1730, 0)


def _copy_artifact(tmp_path: Path) -> Path:
    for f in DEFAULT_ARTIFACT.parent.glob("weather-v1*"):
        shutil.copy(f, tmp_path / f.name)
    return tmp_path / "weather-v1"


def test_missing_artifact_raises(tmp_path: Path) -> None:
    with pytest.raises(WeatherModelError):
        WeatherModel.load(tmp_path / "weather-v1")
    stem = _copy_artifact(tmp_path)
    (tmp_path / "weather-v1.cause-ts.ubj").unlink()
    with pytest.raises(WeatherModelError):
        WeatherModel.load(stem)


def test_corrupt_artifact_raises(tmp_path: Path) -> None:
    stem = _copy_artifact(tmp_path)
    main = tmp_path / "weather-v1.ubj"
    data = bytearray(main.read_bytes())
    data[len(data) // 2] ^= 0xFF
    main.write_bytes(bytes(data))
    with pytest.raises(WeatherModelError, match="corrupt"):
        WeatherModel.load(stem)


def test_bad_metadata_raises(tmp_path: Path) -> None:
    stem = _copy_artifact(tmp_path)
    meta = tmp_path / "weather-v1.meta.json"
    meta.write_text("{not json")
    with pytest.raises(WeatherModelError):
        WeatherModel.load(stem)
    meta.write_text('{"version": 1}')
    with pytest.raises(WeatherModelError):
        WeatherModel.load(stem)


def test_load_accepts_meta_or_ubj_path(model: WeatherModel) -> None:
    for p in (
        DEFAULT_ARTIFACT.with_suffix(".ubj"),
        DEFAULT_ARTIFACT.parent / "weather-v1.meta.json",
    ):
        assert WeatherModel.load(p).meta == model.meta


def test_prediction_fact(model: WeatherModel, demo_obs: list[WxObs]) -> None:
    seg: SegmentPrediction = model.predict_segment(demo_obs, ["KLAL", "KTPA"], T1730, 60)
    fact = model.prediction_fact("LAL-TPA", seg)
    assert isinstance(fact, Fact)
    assert fact.id == fact_ids.prediction("LAL-TPA", T1730 + timedelta(minutes=60))
    assert fact.kind == "prediction" and fact.source == "SkyCheck weather model v1"
    assert fact.values["probability_pct"] == round(seg.p_below_limits * 100)
    assert fact.values["lead_min"] == 60 and not fact.sim
    nums = {float(v) for v in fact.values.values() if isinstance(v, int | float)}
    for n in re.findall(r"\d+(?:\.\d+)?", fact.text):  # every number in text is a value
        assert float(n) in nums
