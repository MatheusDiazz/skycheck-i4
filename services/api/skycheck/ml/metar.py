"""A small, strict-enough METAR parser for history screening and model features.

Pure Python, no dependencies. It reads the US (FAA) METAR/SPECI format as it
appears in the IEM archive and the aviationweather.gov feed and pulls out the
fields SkyCheck needs:

* visibility in statute miles, including mixed fractions (`1 1/2SM`), less-than
  (`M1/4SM`) and greater-than (`P6SM`) values;
* ceiling = the lowest BKN / OVC layer or vertical visibility (VV);
* present weather tokens, with thunderstorm flags (TS, +TSRA, VCTS ...);
* CB / TCU, from the sky groups and from the remarks.

Missing data is kept explicit: `visibility_sm` / `sky` are `None` when the group
is absent or reads `M` / `////` (safety rule 2: missing is never "clear"). CLR
and SKC are *not* missing: they give an empty layer list and no ceiling.

This module decides no colors. Thresholds live in `skycheck/core/thresholds.py`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from fractions import Fraction

__all__ = ["Metar", "MetarParseError", "SkyLayer", "parse_metar", "parse_visibility_sm"]

METERS_PER_SM = 1609.344


class MetarParseError(ValueError):
    """The text is not a METAR we can read (no station / time group)."""


@dataclass(frozen=True)
class SkyLayer:
    cover: str  # FEW | SCT | BKN | OVC | VV
    height_ft: int | None  # None when the height reads ///
    cloud_type: str | None = None  # CB | TCU | None


@dataclass(frozen=True)
class Metar:
    raw: str
    station: str
    observed_at: datetime | None  # UTC; None when no reference month/year was given
    day: int
    hour: int
    minute: int
    report_type: str = "METAR"  # METAR | SPECI
    auto: bool = False
    corrected: bool = False
    wind_dir_deg: int | None = None  # None for VRB or missing
    wind_variable: bool = False
    wind_speed_kt: int | None = None
    wind_gust_kt: int | None = None
    visibility_sm: float | None = None  # None = missing
    visibility_less_than: bool = False  # M prefix: true value below visibility_sm
    visibility_greater_than: bool = False  # P prefix
    weather: tuple[str, ...] = ()  # present weather tokens, e.g. ("+TSRA", "BR")
    sky: tuple[SkyLayer, ...] | None = None  # None = missing; () = CLR/SKC
    temp_c: float | None = None
    dewpoint_c: float | None = None
    altimeter_inhg: float | None = None
    remarks: str = ""
    unparsed: tuple[str, ...] = field(default=())

    # --- derived -----------------------------------------------------------------

    @property
    def ceiling_ft(self) -> int | None:
        """Lowest BKN/OVC/VV height in ft AGL; None if no ceiling or sky is missing."""
        if not self.sky:
            return None
        heights = [
            lyr.height_ft
            for lyr in self.sky
            if lyr.cover in ("BKN", "OVC", "VV") and lyr.height_ft is not None
        ]
        return min(heights) if heights else None

    @property
    def ceiling_unknown(self) -> bool:
        """Sky is missing, or a ceiling layer has no height (e.g. `VV///`)."""
        if self.sky is None:
            return True
        return any(lyr.cover in ("BKN", "OVC", "VV") and lyr.height_ft is None for lyr in self.sky)

    @property
    def has_ts(self) -> bool:
        """Thunderstorm at the station (TS, -TSRA, +TSRA, TSGR ...), not VCTS."""
        return any("TS" in w and not w.startswith("VC") for w in self.weather)

    @property
    def has_vcts(self) -> bool:
        """Thunderstorm in the vicinity (5-10 SM): VCTS."""
        return any(w.startswith("VC") and "TS" in w for w in self.weather)

    @property
    def cb_tcu_in_sky(self) -> bool:
        return bool(self.sky) and any(lyr.cloud_type for lyr in self.sky or ())

    @property
    def cb_tcu_in_remarks(self) -> bool:
        return bool(_CB_TCU_RMK.search(self.remarks))

    @property
    def lightning_in_remarks(self) -> bool:
        return bool(_LTG_RMK.search(self.remarks))

    @property
    def cb_tcu(self) -> bool:
        return self.cb_tcu_in_sky or self.cb_tcu_in_remarks

    @property
    def dewpoint_spread_c(self) -> float | None:
        if self.temp_c is None or self.dewpoint_c is None:
            return None
        return self.temp_c - self.dewpoint_c


# --- token patterns --------------------------------------------------------------

_STATION = re.compile(r"^[A-Z][A-Z0-9]{3}$")
_TIME = re.compile(r"^(\d{2})(\d{2})(\d{2})Z$")
_WIND = re.compile(r"^(\d{3}|VRB|///)(\d{2,3}|//)(?:G(\d{2,3}))?(KT|MPS)$")
_WIND_VAR = re.compile(r"^\d{3}V\d{3}$")
_VIS_SM = re.compile(r"^([MP])?(\d+/\d+|\d+)SM$")
_VIS_WHOLE = re.compile(r"^\d{1,2}$")
_VIS_FRAC_SM = re.compile(r"^(\d+/\d+)SM$")
_VIS_METERS = re.compile(r"^(\d{4})(NDV)?$")
_VIS_MISSING = re.compile(r"^(M|/+)SM$|^/{4}$")
_RVR = re.compile(r"^R\d{2}[LRC]?/")
_WX = re.compile(
    r"^(?:[-+]|VC)?"
    r"(?:MI|PR|BC|DR|BL|SH|TS|FZ)*"
    r"(?:DZ|RA|SN|SG|IC|PL|GR|GS|UP|BR|FG|FU|VA|DU|SA|HZ|PY|PO|SQ|FC|SS|DS)*$"
)
_SKY = re.compile(r"^(FEW|SCT|BKN|OVC)(\d{3}|///)(CB|TCU|///)?$")
_VV = re.compile(r"^VV(\d{3}|///)$")
_CLEAR = {"CLR", "SKC", "NSC", "NCD"}
_TEMP = re.compile(r"^(M?\d{2}|//)/(M?\d{2}|//)?$")
_ALT = re.compile(r"^A(\d{4})$")
_QNH = re.compile(r"^Q(\d{4})$")

_CB_TCU_RMK = re.compile(r"(?<![A-Z])(CB|CBMAM|TCU)(?![A-Z])")
_LTG_RMK = re.compile(r"(?<![A-Z])LTG")


def parse_visibility_sm(text: str) -> tuple[float | None, bool, bool]:
    """Parse a visibility string (`"1 1/2SM"`, `"M1/4SM"`, `"P6SM"`, `"10SM"`).

    Returns (statute miles or None if missing, less_than, greater_than).
    """
    parts = text.split()
    if not parts:
        return None, False, False
    if len(parts) == 2 and _VIS_WHOLE.match(parts[0]):
        m = _VIS_FRAC_SM.match(parts[1])
        if not m:
            raise ValueError(f"bad visibility {text!r}")
        return float(int(parts[0]) + Fraction(m.group(1))), False, False
    if len(parts) != 1:
        raise ValueError(f"bad visibility {text!r}")
    tok = parts[0]
    if _VIS_MISSING.match(tok):
        return None, False, False
    m = _VIS_SM.match(tok)
    if not m:
        raise ValueError(f"bad visibility {text!r}")
    num, _, den = m.group(2).partition("/")
    if den == "0":
        raise ValueError(f"bad visibility {text!r}")
    if den and len(num) == 2 and int(num) >= int(den):
        # Run-together mixed number seen in the archive: "11/2SM" means 1 1/2 SM.
        frac = int(num[0]) + Fraction(int(num[1]), int(den))
    else:
        frac = Fraction(m.group(2))
    return float(frac), m.group(1) == "M", m.group(1) == "P"


# Typos seen in the IEM archive for our stations (human-augmented reports).
_REPAIRS = (
    (re.compile(r"(?<=\s)(\d+(?:/\d+)?)SMSM(?=\s|$)"), r"\1SM"),  # "10SMSM" -> "10SM"
    (re.compile(r"(?<=\s)(\d{1,2}) SM(?=\s|$)"), r"\1SM"),  # "7 SM" -> "7SM"
    (re.compile(r"(?<=\s)<(\d+/\d+SM)(?=\s|$)"), r"M\1"),  # "<1/4SM" -> "M1/4SM"
    (re.compile(r"(?<=\s)0VC(\d{3})(?=\s|$)"), r"OVC\1"),  # zero for letter O: "0VC002"
    (re.compile(r"(?<=\s)(FEW|SCT|BKN|OVC) (\d{3})(?=\s|$)"), r"\1\2"),  # "BKN 005"
)
# Malformed weather tokens that still say thunderstorm ("TS-RA", "-RAVCTS", "TSVCSH").
_TS_LOOSE = re.compile(r"^[-+]?[A-Z+-]*TS[A-Z+-]*$")


def _repair_body(body: str) -> str:
    for pat, rep in _REPAIRS:
        body = pat.sub(rep, body)
    return body


def _loose_ts(tok: str) -> str | None:
    """Map a malformed thunderstorm token to TS or VCTS (never drop a TS signal)."""
    if not _TS_LOOSE.match(tok) or tok.endswith("KT"):
        return None
    if "VCTS" in tok:
        return "VCTS"
    return "+TS" if tok.startswith("+") else "TS"


def _temp(s: str | None) -> float | None:
    if not s or s.startswith("/"):
        return None
    return -float(s[1:]) if s.startswith("M") else float(s)


def _resolve_time(day: int, hour: int, minute: int, ref: datetime | None) -> datetime | None:
    """Turn ddhhmmZ into a datetime using a reference (e.g. the archive timestamp).

    Picks the candidate month (ref's, previous or next) closest to `ref`.
    """
    if ref is None:
        return None
    ref = ref.astimezone(UTC) if ref.tzinfo else ref.replace(tzinfo=UTC)
    best: datetime | None = None
    for dm in (-1, 0, 1):
        y, mo = ref.year, ref.month + dm
        if mo == 0:
            y, mo = y - 1, 12
        elif mo == 13:
            y, mo = y + 1, 1
        try:
            cand = datetime(y, mo, day, hour, minute, tzinfo=UTC)
        except ValueError:
            continue
        if best is None or abs(cand - ref) < abs(best - ref):
            best = cand
    if best is not None and abs(best - ref) > timedelta(days=2):
        return None
    return best


def parse_metar(raw: str, ref_time: datetime | None = None) -> Metar:
    """Parse one METAR/SPECI string.

    `ref_time` (any time within a day or so of the report, e.g. the IEM `valid`
    column) is used to resolve the year and month of `ddhhmmZ`.
    """
    text = " ".join(raw.replace("=", " ").split())
    body, _, remarks = text.partition(" RMK ")
    body = _repair_body(body)
    if body.endswith(" RMK"):
        body = body[: -len(" RMK")]
    tokens = [t for t in body.split(" ") if t and t != "$"]
    remarks = remarks.removesuffix("$").strip()

    report_type = "METAR"
    if tokens and tokens[0] in ("METAR", "SPECI"):
        report_type = tokens.pop(0)
    if len(tokens) < 2 or not _STATION.match(tokens[0]):
        raise MetarParseError(f"no station in {raw!r}")
    station = tokens.pop(0)
    tm = _TIME.match(tokens[0])
    if not tm:
        raise MetarParseError(f"no ddhhmmZ time in {raw!r}")
    tokens.pop(0)
    day, hour, minute = (int(g) for g in tm.groups())

    kw: dict[str, object] = {}
    weather: list[str] = []
    sky: list[SkyLayer] = []
    sky_seen = False
    vis_seen = False
    unparsed: list[str] = []

    i = 0
    while i < len(tokens):
        tok = tokens[i]
        nxt = tokens[i + 1] if i + 1 < len(tokens) else ""
        if tok == "AUTO":
            kw["auto"] = True
        elif tok in ("COR", "CCA", "CCB"):
            kw["corrected"] = True
        elif (m := _WIND.match(tok)) and "wind_speed_kt" not in kw:
            d, spd, gst, unit = m.groups()
            factor = 1.943844 if unit == "MPS" else 1.0
            kw["wind_variable"] = d == "VRB"
            kw["wind_dir_deg"] = int(d) if d.isdigit() else None
            kw["wind_speed_kt"] = round(int(spd) * factor) if spd.isdigit() else None
            kw["wind_gust_kt"] = round(int(gst) * factor) if gst else None
        elif _WIND_VAR.match(tok):
            pass  # variable direction range: not needed
        elif not vis_seen and _VIS_WHOLE.match(tok) and _VIS_FRAC_SM.match(nxt):
            v, lt, gt = parse_visibility_sm(f"{tok} {nxt}")
            kw.update(visibility_sm=v, visibility_less_than=lt, visibility_greater_than=gt)
            vis_seen = True
            i += 1
        elif not vis_seen and (_VIS_SM.match(tok) or _VIS_MISSING.match(tok)):
            v, lt, gt = parse_visibility_sm(tok)
            kw.update(visibility_sm=v, visibility_less_than=lt, visibility_greater_than=gt)
            vis_seen = True
        elif not vis_seen and (m := _VIS_METERS.match(tok)) and "wind_speed_kt" in kw:
            meters = int(m.group(1))
            kw["visibility_sm"] = 6.2137 if meters == 9999 else meters / METERS_PER_SM
            kw["visibility_greater_than"] = meters == 9999
            vis_seen = True
        elif tok == "CAVOK":
            kw["visibility_sm"] = 6.2137
            kw["visibility_greater_than"] = True
            vis_seen = sky_seen = True
        elif _RVR.match(tok):
            pass
        elif (m := _SKY.match(tok)) is not None:
            cover, h, ctype = m.groups()
            sky.append(
                SkyLayer(
                    cover=cover,
                    height_ft=int(h) * 100 if h.isdigit() else None,
                    cloud_type=ctype if ctype in ("CB", "TCU") else None,
                )
            )
            sky_seen = True
        elif (m := _VV.match(tok)) is not None:
            h = m.group(1)
            sky.append(SkyLayer("VV", int(h) * 100 if h.isdigit() else None))
            sky_seen = True
        elif tok in _CLEAR:
            sky_seen = True
        elif (m := _TEMP.match(tok)) is not None:
            kw["temp_c"] = _temp(m.group(1))
            kw["dewpoint_c"] = _temp(m.group(2))
        elif (m := _ALT.match(tok)) is not None:
            kw["altimeter_inhg"] = int(m.group(1)) / 100.0
        elif (m := _QNH.match(tok)) is not None:
            kw["altimeter_inhg"] = round(int(m.group(1)) * 0.0295300, 2)
        elif tok not in ("", "-", "+", "VC") and _WX.match(tok):
            weather.append(tok)
        elif (ts := _loose_ts(tok)) is not None:
            weather.append(ts)
            unparsed.append(tok)  # keep the evidence that it was repaired
        else:
            unparsed.append(tok)
        i += 1

    return Metar(
        raw=raw,
        station=station,
        observed_at=_resolve_time(day, hour, minute, ref_time),
        day=day,
        hour=hour,
        minute=minute,
        report_type=report_type,
        weather=tuple(weather),
        sky=tuple(sky) if sky_seen else None,
        remarks=remarks,
        unparsed=tuple(unparsed),
        **kw,  # type: ignore[arg-type]
    )
