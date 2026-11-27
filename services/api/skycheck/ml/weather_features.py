"""Features for the weather model (#1), shared by training (`models/weather/`) and serving.

Training and inference call the *same* function (`build_features`), so there is no
train/serve skew. Everything here is pure and clock-free.

No leakage, by construction: every feature at issue time `t` reads only observations with
`observed_at <= t` (and not older than `LOOKBACK`). `tests/ml/test_weather_features.py`
perturbs data after `t` and checks the features do not change.

Missing inputs are NaN (XGBoost routes them on its learned default branch). A reported sky
without a ceiling (CLR/SKC/FEW/SCT) is not missing: it is encoded as `CEIL_NONE_FT`.

This module decides no colors and holds no thresholds; the label (training only) lives in
`models/weather/labels.py` and imports `skycheck.core.thresholds`.
"""

from __future__ import annotations

import bisect
import math
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

FEATURE_SET_VERSION = 1
LOOKBACK = timedelta(hours=6)  # nothing older than this before t is ever read
TREND_MATCH = timedelta(minutes=90)  # "value k hours ago" = latest obs <= t-k within this
NEIGHBOR_RADIUS_KM = 150.0
NEIGHBOR_MIN_KM = 10.0  # floor on distance for 1/d weights
CEIL_NONE_FT = 15_000.0  # sky reported, no BKN/OVC/VV layer ("unlimited")
VIS_CAP_MI = 10.0
NO_TS_MIN = 999.0  # "minutes since last TS" when there was none in LOOKBACK
NO_TS_KM = 300.0  # "nearest neighbor with TS" when none had one
LOCAL_TZ = ZoneInfo("America/New_York")

_PRECIP = re.compile(r"(RA|DZ|SN|GR|GS|PL|UP)")
_OBSCURATION = re.compile(r"(BR|FG|HZ|FU)")
_CB_TCU_TEXT = re.compile(r"(?<![A-Z])(CB|CBMAM|TCU)(?![A-Z])")


@dataclass(frozen=True)
class WxObs:
    """One parsed METAR/SPECI, as the model needs it. Missing values are None."""

    station: str  # ICAO, e.g. "KLAL"
    observed_at: datetime  # UTC, tz-aware
    visibility_mi: float | None
    sky_reported: bool  # False = sky group missing / unreadable (rule 2)
    ceiling_ft: float | None  # lowest BKN/OVC/VV; None = no ceiling (or sky missing)
    weather: tuple[str, ...] = ()
    cb_tcu: bool = False  # CB/TCU in sky groups or remarks
    temp_c: float | None = None
    dewpoint_c: float | None = None
    wind_dir_deg: float | None = None  # None for VRB / calm / missing
    wind_speed_kt: float | None = None
    wind_gust_kt: float | None = None
    altimeter_inhg: float | None = None

    @property
    def ts(self) -> bool:
        """Thunderstorm at the station (TS, +TSRA, TSGR ...), not VCTS."""
        return any("TS" in w and not w.startswith("VC") for w in self.weather)

    @property
    def vcts(self) -> bool:
        return any(w.startswith("VC") and "TS" in w for w in self.weather)

    @property
    def precip(self) -> bool:
        return any(_PRECIP.search(w) and not w.startswith("VC") for w in self.weather)

    @property
    def showers(self) -> bool:
        return any("SH" in w for w in self.weather)

    @property
    def obscuration(self) -> bool:
        return any(_OBSCURATION.search(w) for w in self.weather)


# ------------------------------------------------------------------ adapters
def obs_from_metar(m: Any, *, station: str | None = None) -> WxObs:
    """Adapter from a `models.common.metar.Metar` (duck-typed: the image has no `models/`).

    Raises ValueError when the report has no resolvable observation time.
    """
    if m.observed_at is None:
        raise ValueError(f"METAR without a resolvable time: {m.raw!r}")
    unknown_ceiling = bool(m.ceiling_unknown)
    ceiling = m.ceiling_ft
    return WxObs(
        station=station or m.station,
        observed_at=m.observed_at.astimezone(UTC),
        visibility_mi=m.visibility_sm,
        sky_reported=not unknown_ceiling,
        ceiling_ft=None if unknown_ceiling or ceiling is None else float(ceiling),
        weather=tuple(m.weather),
        cb_tcu=bool(m.cb_tcu),
        temp_c=m.temp_c,
        dewpoint_c=m.dewpoint_c,
        wind_dir_deg=None if m.wind_dir_deg is None else float(m.wind_dir_deg),
        wind_speed_kt=None if m.wind_speed_kt is None else float(m.wind_speed_kt),
        wind_gust_kt=None if m.wind_gust_kt is None else float(m.wind_gust_kt),
        altimeter_inhg=m.altimeter_inhg,
    )


def obs_from_metar_text(raw: str, ref_time: datetime, *, station: str | None = None) -> WxObs:
    """Parse raw METAR text with the repo parser `models/common/metar.py`.

    The parser lives at the repo root (shared with the history screen). It is imported
    lazily so the API image works without it; there, use `obs_from_awc_json`.
    """
    import importlib

    metar_mod = importlib.import_module("models.common.metar")
    return obs_from_metar(metar_mod.parse_metar(raw, ref_time=ref_time), station=station)


_HPA_PER_INHG = 33.8639


def _num(v: Any) -> float | None:
    if isinstance(v, bool) or not isinstance(v, int | float):
        return None
    return float(v)


def obs_from_awc_json(data: Mapping[str, Any]) -> WxObs:
    """Adapter from one aviationweather.gov METAR JSON record (the cycle's raw payload).

    Visibility uses the ingest parser; a BKN/OVC/VV layer without a base is a missing sky.
    Raises ValueError when the record has no station or time.
    """
    from skycheck.ingest.obs import parse_visibility_mi  # ingest's public helper

    icao = data.get("icaoId")
    obs_time = data.get("obsTime")
    if not isinstance(icao, str) or isinstance(obs_time, bool):
        raise ValueError("AWC METAR record without icaoId/obsTime")
    if isinstance(obs_time, int | float):
        observed_at = datetime.fromtimestamp(obs_time, tz=UTC)
    elif isinstance(obs_time, str):
        observed_at = datetime.fromisoformat(obs_time.replace("Z", "+00:00")).astimezone(UTC)
    else:
        raise ValueError("AWC METAR record without icaoId/obsTime")

    clouds = data.get("clouds")
    sky_reported = isinstance(clouds, list) and bool(clouds)
    ceilings: list[float] = []
    cb_tcu = False
    if sky_reported and isinstance(clouds, list):
        for layer in clouds:
            if not isinstance(layer, dict) or not isinstance(layer.get("cover"), str):
                sky_reported = False
                break
            cover = str(layer["cover"]).upper()
            base = _num(layer.get("base"))
            if cover in ("BKN", "OVC", "OVX", "VV"):
                if base is None:
                    sky_reported = False
                    break
                ceilings.append(base)
            if layer.get("type") in ("CB", "TCU"):
                cb_tcu = True
    raw_ob = data.get("rawOb")
    if isinstance(raw_ob, str) and _CB_TCU_TEXT.search(raw_ob):
        cb_tcu = True
    wx = data.get("wxString")
    wdir = data.get("wdir")
    altim_hpa = _num(data.get("altim"))
    return WxObs(
        station=icao,
        observed_at=observed_at,
        visibility_mi=parse_visibility_mi(data.get("visib")),
        sky_reported=sky_reported,
        ceiling_ft=min(ceilings) if (sky_reported and ceilings) else None,
        weather=tuple(wx.split()) if isinstance(wx, str) else (),
        cb_tcu=cb_tcu,
        temp_c=_num(data.get("temp")),
        dewpoint_c=_num(data.get("dewp")),
        wind_dir_deg=_num(wdir),
        wind_speed_kt=_num(data.get("wspd")),
        wind_gust_kt=_num(data.get("wgst")),
        altimeter_inhg=None if altim_hpa is None else round(altim_hpa / _HPA_PER_INHG, 2),
    )


# ------------------------------------------------------------------ station series
class StationSeries:
    """One station's observations sorted by time, with leak-proof window lookups."""

    def __init__(self, obs: Iterable[WxObs]) -> None:
        # Stable sort; for equal times the later item wins in `latest` (e.g. a COR).
        self.obs: list[WxObs] = sorted(obs, key=lambda o: o.observed_at)
        self.t: list[float] = [o.observed_at.timestamp() for o in self.obs]

    def _upto(self, t: float) -> int:
        """Index one past the last obs with time <= t."""
        return bisect.bisect_right(self.t, t)

    def window(self, t: float, seconds: float) -> list[WxObs]:
        """Obs with t - seconds < time <= t."""
        hi = self._upto(t)
        lo = bisect.bisect_right(self.t, t - seconds, 0, hi)
        return self.obs[lo:hi]

    def latest(self, t: float, max_age_s: float) -> WxObs | None:
        hi = self._upto(t)
        if hi == 0 or t - self.t[hi - 1] > max_age_s:
            return None
        return self.obs[hi - 1]


def group_by_station(obs: Iterable[WxObs]) -> dict[str, StationSeries]:
    by: dict[str, list[WxObs]] = {}
    for o in obs:
        by.setdefault(o.station, []).append(o)
    return {k: StationSeries(v) for k, v in by.items()}


# ------------------------------------------------------------------ feature helpers
NAN = float("nan")


def _vis(o: WxObs | None) -> float:
    if o is None or o.visibility_mi is None:
        return NAN
    return min(o.visibility_mi, VIS_CAP_MI)


def _ceil(o: WxObs | None) -> float:
    if o is None or not o.sky_reported:
        return NAN
    return CEIL_NONE_FT if o.ceiling_ft is None else min(o.ceiling_ft, CEIL_NONE_FT)


def _spread(o: WxObs | None) -> float:
    if o is None or o.temp_c is None or o.dewpoint_c is None:
        return NAN
    return o.temp_c - o.dewpoint_c


def _attr(o: WxObs | None, name: str) -> float:
    if o is None:
        return NAN
    v = getattr(o, name)
    return NAN if v is None else float(v)


def _nanmin(vals: Iterable[float]) -> float:
    xs = [v for v in vals if not math.isnan(v)]
    return min(xs) if xs else NAN


def _nanmax(vals: Iterable[float]) -> float:
    xs = [v for v in vals if not math.isnan(v)]
    return max(xs) if xs else NAN


def _diff(a: float, b: float) -> float:
    return a - b  # NaN propagates


def _any(win: Sequence[WxObs], prop: str) -> float:
    return 1.0 if any(getattr(o, prop) for o in win) else 0.0


def _ts_any(o: WxObs) -> bool:
    return o.ts or o.vcts


def station_features(series: StationSeries | None, t: float) -> dict[str, float]:
    """Own-station features at epoch time t (reads only obs with time <= t)."""
    h = 3600.0
    if series is None:
        win6: list[WxObs] = []
        latest = None
    else:
        win6 = series.window(t, LOOKBACK.total_seconds())
        latest = series.latest(t, LOOKBACK.total_seconds())
    win1 = [o for o in win6 if o.observed_at.timestamp() > t - h]
    win3 = [o for o in win6 if o.observed_at.timestamp() > t - 3 * h]

    def back(k: float) -> WxObs | None:
        return None if series is None else series.latest(t - k * h, TREND_MATCH.total_seconds())

    b1, b2, b3 = back(1), back(2), back(3)
    vis_now, ceil_now, spread_now = _vis(latest), _ceil(latest), _spread(latest)
    alt_now = _attr(latest, "altimeter_inhg")
    spd = _attr(latest, "wind_speed_kt")
    gust = _attr(latest, "wind_gust_kt")
    if math.isnan(gust):
        gust = spd
    wdir = _attr(latest, "wind_dir_deg")
    wsin = 0.0 if math.isnan(wdir) else math.sin(math.radians(wdir))
    wcos = 0.0 if math.isnan(wdir) else math.cos(math.radians(wdir))
    if latest is None:
        wsin = wcos = NAN
    ts_times = [o.observed_at.timestamp() for o in win6 if _ts_any(o)]
    return {
        "obs_age_min": NAN if latest is None else (t - latest.observed_at.timestamp()) / 60.0,
        "n_obs_1h": float(len(win1)),
        "n_obs_3h": float(len(win3)),
        "vis_now": vis_now,
        "ceil_now": ceil_now,
        "vis_min_1h": _nanmin(_vis(o) for o in win1),
        "vis_min_3h": _nanmin(_vis(o) for o in win3),
        "ceil_min_1h": _nanmin(_ceil(o) for o in win1),
        "ceil_min_3h": _nanmin(_ceil(o) for o in win3),
        "vis_d1h": _diff(vis_now, _vis(b1)),
        "vis_d2h": _diff(vis_now, _vis(b2)),
        "vis_d3h": _diff(vis_now, _vis(b3)),
        "ceil_d1h": _diff(ceil_now, _ceil(b1)),
        "ceil_d2h": _diff(ceil_now, _ceil(b2)),
        "ceil_d3h": _diff(ceil_now, _ceil(b3)),
        "temp_now": _attr(latest, "temp_c"),
        "dew_now": _attr(latest, "dewpoint_c"),
        "spread_now": spread_now,
        "spread_d1h": _diff(spread_now, _spread(b1)),
        "spread_d3h": _diff(spread_now, _spread(b3)),
        "temp_d1h": _diff(_attr(latest, "temp_c"), _attr(b1, "temp_c")),
        "wind_spd": spd,
        "wind_gust": gust,
        "wind_sin": wsin,
        "wind_cos": wcos,
        "gust_max_1h": _nanmax(
            _attr(o, "wind_gust_kt") if o.wind_gust_kt is not None else _attr(o, "wind_speed_kt")
            for o in win1
        ),
        "alt_now": alt_now,
        "alt_d1h": _diff(alt_now, _attr(b1, "altimeter_inhg")) * 100.0,
        "alt_d3h": _diff(alt_now, _attr(b3, "altimeter_inhg")) * 100.0,
        "ts_now": NAN if latest is None else float(latest.ts),
        "vcts_now": NAN if latest is None else float(latest.vcts),
        "ts_1h": _any(win1, "ts"),
        "ts_3h": _any(win3, "ts"),
        "vcts_1h": _any(win1, "vcts"),
        "vcts_3h": _any(win3, "vcts"),
        "cbtcu_1h": _any(win1, "cb_tcu"),
        "cbtcu_3h": _any(win3, "cb_tcu"),
        "precip_1h": _any(win1, "precip"),
        "showers_3h": _any(win3, "showers"),
        "obscur_now": NAN if latest is None else float(latest.obscuration),
        "min_since_ts": (t - max(ts_times)) / 60.0 if ts_times else NO_TS_MIN,
    }


def haversine_km(a: tuple[float, float], b: tuple[float, float]) -> float:
    """Great-circle distance between (lat, lon) points in km."""
    lat1, lon1 = map(math.radians, a)
    lat2, lon2 = map(math.radians, b)
    s = (
        math.sin((lat2 - lat1) / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    )
    return 2 * 6371.0 * math.asin(math.sqrt(s))


def neighbor_features(
    station: str,
    own: Mapping[str, Mapping[str, float]],
    coords: Mapping[str, tuple[float, float]],
) -> dict[str, float]:
    """Corridor neighbors' TS / low-visibility signals, weighted by 1/distance.

    `own` maps each station to its `station_features` at the same t (so no leakage).
    """
    ts_w = ts3_w = w_sum = vis_w = vis_wsum = 0.0
    ts_any = ts3_any = cb_any = 0.0
    nearest_ts = NO_TS_KM
    vis_min = ceil_min = NAN
    if station in coords:
        for other, f in own.items():
            if other == station or other not in coords:
                continue
            d = haversine_km(coords[station], coords[other])
            if d > NEIGHBOR_RADIUS_KM:
                continue
            w = 1.0 / max(d, NEIGHBOR_MIN_KM)
            ts1 = max(f["ts_1h"], f["vcts_1h"])
            ts3 = max(f["ts_3h"], f["vcts_3h"])
            w_sum += w
            ts_w += w * ts1
            ts3_w += w * ts3
            ts_any = max(ts_any, ts1)
            ts3_any = max(ts3_any, ts3)
            cb_any = max(cb_any, f["cbtcu_1h"])
            if ts1:
                nearest_ts = min(nearest_ts, d)
            v = f["vis_min_1h"]
            if not math.isnan(v):
                vis_w += w * v
                vis_wsum += w
            vis_min = _nanmin([vis_min, v])
            ceil_min = _nanmin([ceil_min, f["ceil_min_1h"]])
    return {
        "nbr_ts_w1h": ts_w / w_sum if w_sum else NAN,
        "nbr_ts_w3h": ts3_w / w_sum if w_sum else NAN,
        "nbr_ts_any_1h": ts_any,
        "nbr_ts_any_3h": ts3_any,
        "nbr_ts_nearest_km": nearest_ts,
        "nbr_cbtcu_any_1h": cb_any,
        "nbr_vis_min_1h": vis_min,
        "nbr_vis_w1h": vis_w / vis_wsum if vis_wsum else NAN,
        "nbr_ceil_min_1h": ceil_min,
    }


def time_features(t: datetime, lead_h: float) -> dict[str, float]:
    local = t.astimezone(LOCAL_TZ)
    target = (t + timedelta(hours=lead_h)).astimezone(LOCAL_TZ)
    hr = local.hour + local.minute / 60.0
    thr = target.hour + target.minute / 60.0
    doy = local.timetuple().tm_yday
    two_pi = 2 * math.pi
    return {
        "lead_h": float(lead_h),
        "hour_sin": math.sin(two_pi * hr / 24),
        "hour_cos": math.cos(two_pi * hr / 24),
        "target_hour_sin": math.sin(two_pi * thr / 24),
        "target_hour_cos": math.cos(two_pi * thr / 24),
        "doy_sin": math.sin(two_pi * doy / 365.25),
        "doy_cos": math.cos(two_pi * doy / 365.25),
        "month": float(local.month),
    }


STATION_FEATURE_NAMES: tuple[str, ...] = tuple(station_features(None, 0.0))
NEIGHBOR_FEATURE_NAMES: tuple[str, ...] = tuple(neighbor_features("", {}, {}))
TIME_FEATURE_NAMES: tuple[str, ...] = tuple(time_features(datetime(2026, 1, 1, tzinfo=UTC), 0))


def feature_names(stations: Sequence[str]) -> list[str]:
    return [
        *STATION_FEATURE_NAMES,
        *NEIGHBOR_FEATURE_NAMES,
        *TIME_FEATURE_NAMES,
        *(f"st_{s}" for s in stations),
    ]


def build_features(
    series: Mapping[str, StationSeries],
    station: str,
    t: datetime,
    lead_h: float,
    *,
    stations: Sequence[str],
    coords: Mapping[str, tuple[float, float]],
    own_cache: dict[str, dict[str, float]] | None = None,
) -> list[float]:
    """The model's feature vector, in `feature_names(stations)` order.

    `own_cache` (station -> station_features at this t) lets callers reuse the per-station
    work across stations and leads at the same t; pass an empty dict per t.
    """
    if t.tzinfo is None:
        raise ValueError("issue time must be tz-aware UTC")
    ts = t.timestamp()
    own = own_cache if own_cache is not None else {}
    for s in stations:
        if s not in own:
            own[s] = station_features(series.get(s), ts)
    row = dict(own[station]) if station in own else station_features(series.get(station), ts)
    row.update(neighbor_features(station, own, coords))
    row.update(time_features(t, lead_h))
    for s in stations:
        row[f"st_{s}"] = 1.0 if s == station else 0.0
    return [row[n] for n in feature_names(stations)]
