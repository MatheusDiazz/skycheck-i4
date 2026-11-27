"""Weather-model label: follows core/thresholds.py (no copied numbers), unknown is excluded."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from models.weather import labels

from skycheck.core import thresholds
from skycheck.ml.weather_features import StationSeries, WxObs

T = datetime(2026, 6, 18, 18, 0, tzinfo=UTC)
VIS = float(thresholds.VIS_MIN.value)
CEIL = float(thresholds.CEIL_MIN.value)


def _o(
    vis: float | None = 10.0,
    ceil: float | None = None,
    wx: tuple[str, ...] = (),
    sky: bool = True,
    t: datetime = T,
) -> WxObs:
    return WxObs(
        station="KLAL",
        observed_at=t,
        visibility_mi=vis,
        sky_reported=sky,
        ceiling_ft=ceil,
        weather=wx,
    )


def test_uses_the_threshold_objects() -> None:
    assert labels.VIS_MIN is thresholds.VIS_MIN
    assert labels.CEIL_MIN is thresholds.CEIL_MIN
    assert thresholds.METAR_MAX_AGE.value * 60 == labels.MAX_AGE_S


def test_no_threshold_numbers_copied_into_label_code() -> None:
    src = Path(labels.__file__).read_text()
    code = "\n".join(line.split("#")[0] for line in src.splitlines())
    for n in ("1000", "1,000", "90"):
        assert n not in code
    assert "< 3" not in code and "<3" not in code


@pytest.mark.parametrize(
    ("obs", "below"),
    [
        (_o(vis=VIS), False),  # exactly the minimum is not below
        (_o(vis=VIS - 0.25), True),
        (_o(ceil=CEIL), False),
        (_o(ceil=CEIL - 100), True),
        (_o(ceil=None), False),  # CLR: no ceiling, reported sky
        (_o(wx=("+TSRA",)), True),
        (_o(wx=("VCTS",)), True),
        (_o(wx=("VCSH",)), False),
        (_o(wx=("-RA", "BR")), False),
    ],
)
def test_label_table(obs: WxObs, below: bool) -> None:
    lab = labels.label_obs(obs)
    assert lab is not None and lab.below is below


def test_components() -> None:
    lab = labels.label_obs(_o(vis=VIS - 1, ceil=CEIL - 1, wx=("TS",)))
    assert lab is not None and lab.ts and lab.vis and lab.ceiling


def test_missing_fields_are_unknown() -> None:
    assert labels.label_obs(_o(vis=None)) is None
    assert labels.label_obs(_o(sky=False)) is None
    assert labels.label_obs(_o(vis=None, wx=("TS",))) is None  # follows rule 2 strictly


def test_stale_observation_is_unknown() -> None:
    age = timedelta(minutes=float(thresholds.METAR_MAX_AGE.value))
    series = StationSeries([_o(vis=1.0, t=T - age)])
    assert labels.label_at(series, T) is not None  # exactly the limit is still fresh
    assert labels.label_at(series, T + timedelta(minutes=1)) is None
    assert labels.label_at(None, T) is None
    # The newest report at or before T is used; later reports are not.
    series = StationSeries([_o(vis=1.0, t=T - timedelta(minutes=30)), _o(t=T + timedelta(1))])
    lab = labels.label_at(series, T)
    assert lab is not None and lab.below
