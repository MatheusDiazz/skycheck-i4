"""Hazard bbox margin and window conventions (thresholds with a source, rule 9)."""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta

from skycheck.contracts import HazardArea
from skycheck.core import thresholds as th
from skycheck.core.rules import _in_force
from skycheck.ingest.aviationweather import BBOX, PIREP_BBOX
from skycheck.ingest.hazards import GAIRMET_SNAPSHOT_SPAN, in_force

MI_PER_DEG_LAT = 68.7  # smallest value over the corridor latitudes (68.7-69.4)
MI_PER_DEG_LON_AT_NORTH_EDGE = 69.17 * math.cos(math.radians(28.9))  # shortest degree of lon


def test_margin_covers_the_thunderstorm_radius_in_both_directions() -> None:
    m = th.BBOX_MARGIN_DEG.value
    assert th.BBOX_MARGIN_DEG.source == "TEAM DEMO SETTING"
    assert m * MI_PER_DEG_LAT >= th.TS_RADIUS.value
    assert m * MI_PER_DEG_LON_AT_NORTH_EDGE >= th.TS_RADIUS.value


def test_pirep_box_extends_the_corridor_box_by_the_margin() -> None:
    m = th.BBOX_MARGIN_DEG.value
    assert (BBOX[0] - m, BBOX[1] - m, BBOX[2] + m, BBOX[3] + m) == PIREP_BBOX
    tpa_lon = -82.53325  # the west-most vertiport; the old edge (-82.8) was only ~16 mi away
    assert (tpa_lon - PIREP_BBOX[1]) * MI_PER_DEG_LON_AT_NORTH_EDGE >= th.TS_RADIUS.value


def test_gairmet_span_is_a_labeled_threshold() -> None:
    assert timedelta(hours=th.GAIRMET_SNAPSHOT_SPAN.value) == GAIRMET_SNAPSHOT_SPAN
    assert th.GAIRMET_SNAPSHOT_SPAN.source == "TEAM DEMO SETTING"


def test_rules_and_ingest_agree_on_the_half_open_window() -> None:
    t0 = datetime(2026, 6, 18, 18, 0, tzinfo=UTC)
    for feed in ("cwa", "gairmet"):
        area = HazardArea(
            id="x",
            feed=feed,  # type: ignore[arg-type]
            hazard="ts",
            geometry={},
            valid_from=t0,
            valid_to=t0 + timedelta(hours=1),
        )
        for dt in (-1, 0, 30, 59, 60, 61):
            t = t0 + timedelta(minutes=dt)
            assert _in_force(area, t) == in_force(area, t), (feed, dt)
        assert in_force(area, t0) and not in_force(area, t0 + timedelta(hours=1))
