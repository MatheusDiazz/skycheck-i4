"""Accuracy tab data (M9): map evals/results/*.json into an `AccuracyReport`.

Read-only and offline. Every number comes straight from a committed result file; nothing here
re-scores or tunes anything. A missing file is skipped; a file that cannot be read or has an
unexpected shape becomes an eval with the note "result file unreadable" instead of an error,
so one broken file never hides the others (or the missed-danger rate).

Order inside each eval: missed danger first when the eval has it (the first thing judges ask).
"""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Callable, Mapping
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from skycheck.contracts import AccuracyEval, AccuracyMetric, AccuracyReport

LOG = logging.getLogger(__name__)

Unit = Literal["ratio", "pct", "mi", "ft", "s", "min", "count"]
Better = Literal["lower", "higher"]

UNREADABLE = "result file unreadable"
ADR_0007_NOTE = (
    "The model alone does not meet the ship rule (beat persistence on missed danger). The "
    "product never uses it alone: at every ETA the current-observation rules still apply and "
    "the more cautious of the two wins, max(model, observation rules) (ADR 0007)."
)


# ---------------------------------------------------------------- small helpers
def _num(v: Any) -> float | None:
    if isinstance(v, bool) or not isinstance(v, int | float):
        return None
    f = float(v)
    return f if math.isfinite(f) else None


def _met(
    value: float | None, better: Better, target: float | None, baseline: float | None
) -> bool | None:
    if value is None:
        return None
    if target is not None:
        return value <= target if better == "lower" else value >= target
    if baseline is not None:
        return value < baseline if better == "lower" else value > baseline
    return None


def _metric(
    name: str,
    label: str,
    value: Any,
    unit: Unit,
    better: Better,
    *,
    target: Any = None,
    baseline: Any = None,
    baseline_label: str | None = None,
) -> AccuracyMetric:
    v, t, b = _num(value), _num(target), _num(baseline)
    return AccuracyMetric(
        name=name,
        label=label,
        value=v,
        unit=unit,
        better=better,
        target=t,
        baseline=b,
        baseline_label=baseline_label if b is not None else None,
        met=_met(v, better, t, b),
    )


def _parse_time(v: Any) -> datetime | None:
    if not isinstance(v, str):
        return None
    try:
        t = datetime.fromisoformat(v)
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=UTC)


def _day_before(v: Any) -> str:
    """'2026-11-01' (exclusive end) -> '2026-10-31'."""
    try:
        return (date.fromisoformat(str(v)[:10]) - timedelta(days=1)).isoformat()
    except ValueError:
        return str(v)


def _zstamp(v: Any) -> str:
    t = _parse_time(v)
    return t.astimezone(UTC).strftime("%Y-%m-%d %H:%MZ") if t else str(v)


def _notes(raw: Any) -> list[str]:
    if isinstance(raw, str):
        return [raw]
    if isinstance(raw, list):
        return [str(n) for n in raw]
    return []


def _lead_label(lead: str) -> str:
    return "now" if lead in ("0h", "0") else f"+{lead.removesuffix('h')} h"


# ---------------------------------------------------------------- weather (model #1)
def _weather(d: Mapping[str, Any], file: str) -> AccuracyEval:
    by_lead: Mapping[str, Any] = d["metrics_by_lead"]
    base: Mapping[str, Any] = d.get("baselines", {})
    thr = d.get("operating_threshold", {})
    cut = f"at_{float(thr.get('value', 0.3)):.2f}"
    leads = sorted(by_lead, key=lambda k: float(str(k).removesuffix("h")))
    persist = base.get("persistence", {})
    system = base.get("model_or_persistence", {})
    clim = base.get("climatology", {})

    def at(src: Mapping[str, Any], lead: str, key: str) -> Any:
        return (src.get(lead) or {}).get(cut, {}).get(key)

    missed: list[AccuracyMetric] = []
    false_alarm: list[AccuracyMetric] = []
    brier: list[AccuracyMetric] = []
    for lead in leads:
        when = _lead_label(lead)
        p_md = at(persist, lead, "missed_danger_rate")
        if lead in system:
            missed.append(
                _metric(
                    f"missed_danger_rate_{lead}",
                    f"Missed danger {when}: said OK, was below limits "
                    "(model + observation rules, as the product uses it)",
                    at(system, lead, "missed_danger_rate"),
                    "ratio",
                    "lower",
                    baseline=p_md,
                    baseline_label="persistence (it stays the same)",
                )
            )
        missed.append(
            _metric(
                f"missed_danger_rate_model_only_{lead}",
                f"Missed danger {when}, model alone",
                by_lead[lead].get(cut, {}).get("missed_danger_rate"),
                "ratio",
                "lower",
                baseline=p_md,
                baseline_label="persistence (it stays the same)",
            )
        )
        fa_src = system if lead in system else by_lead
        false_alarm.append(
            _metric(
                f"false_alarm_rate_{lead}",
                f"False alarms {when}: share of fine cases flagged below limits"
                + (" (model + observation rules)" if lead in system else " (model alone)"),
                (fa_src.get(lead) or {}).get(cut, {}).get("false_alarm_rate"),
                "ratio",
                "lower",
                baseline=at(persist, lead, "false_alarm_rate"),
                baseline_label="persistence (it stays the same)",
            )
        )
        brier.append(
            _metric(
                f"brier_{lead}",
                f"Brier score {when}, model alone (0 = perfect probabilities)",
                by_lead[lead].get("brier"),
                "ratio",
                "lower",
                baseline=(clim.get(lead) or {}).get("brier"),
                baseline_label="climatology (usual rate for that hour and month)",
            )
        )

    test = d.get("test_range", {})
    period = f"{test.get('start', '?')} to {_day_before(test.get('end_exclusive', '?'))}"
    ship = d.get("ship_rule_met")
    notes: list[str] = []
    if ship is False:
        notes.append(ADR_0007_NOTE)
    notes.append(
        f"Operating threshold: p > {thr.get('value')} ({thr.get('source', 'unknown source')})."
    )
    train = d.get("train_range", {})
    train_end = _day_before(train.get("end_exclusive", "?"))
    notes.append(
        f"Train {train.get('start', '?')} to {train_end}; test {period} (storm season), "
        "split by time."
    )
    notes.extend(_notes(d.get("notes")))
    return AccuracyEval(
        id="weather",
        title="Weather model: below limits in the next 0-3 h",
        model=str(d.get("model")) if d.get("model") else None,
        provider="SkyCheck",
        test_period=period,
        set_size=int(d["set_sizes"]["test"]) if "set_sizes" in d else None,
        generated_at=_parse_time(d.get("generated_at")),
        metrics=[*missed, *false_alarm, *brier],
        targets_met=ship if isinstance(ship, bool) else None,
        notes=notes,
        file=file,
    )


# ---------------------------------------------------------------- trajectory model (#3)
def _traffic_model(d: Mapping[str, Any], file: str) -> AccuracyEval:
    test = d["test"]
    metrics_by_h: Mapping[str, Any] = test["metrics"]
    target_cov = _num(d.get("chosen", {}).get("radius", {}).get("target_coverage"))
    out: list[AccuracyMetric] = []
    for h in ("2min", "6min", "10min"):
        m = metrics_by_h.get(h)
        if not m:
            continue
        mins = h.removesuffix("min")
        learned, dr = m.get("learned", {}), m.get("dead_reckoning", {})
        union = m.get("cautious_union", {})
        out.append(
            _metric(
                f"median_error_mi_{h}",
                f"Typical position error {mins} min ahead (median), learned model",
                learned.get("median_error_mi"),
                "mi",
                "lower",
                baseline=dr.get("median_error_mi"),
                baseline_label="dead reckoning (straight line)",
            )
        )
        out.append(
            _metric(
                f"p90_error_mi_{h}",
                f"Large position error {mins} min ahead (9 in 10 are smaller), learned model",
                learned.get("p90_error_mi"),
                "mi",
                "lower",
                baseline=dr.get("p90_error_mi"),
                baseline_label="dead reckoning (straight line)",
            )
        )
        out.append(
            _metric(
                f"coverage_{h}",
                f"Aircraft inside its uncertainty circle {mins} min ahead, learned model",
                learned.get("coverage"),
                "ratio",
                "higher",
                target=target_cov,
                baseline=dr.get("coverage"),
                baseline_label="dead reckoning (straight line)",
            )
        )
        if union:
            out.append(
                _metric(
                    f"coverage_cautious_{h}",
                    f"Aircraft inside either circle {mins} min ahead "
                    "(what the conflict check uses: the more cautious of both)",
                    union.get("coverage"),
                    "ratio",
                    "higher",
                    target=target_cov,
                )
            )
    rng = test.get("range", {})
    cov_met = [m.met for m in out if m.name.startswith("coverage") and m.met is not None]
    notes = [str(d["baseline"])] if d.get("baseline") else []
    if d.get("cautious_union_note"):
        notes.append(str(d["cautious_union_note"]))
    night = d.get("test_night", {})
    if night.get("windows"):
        notes.append(
            f"A separate night test set ({night['windows']} windows, "
            f"{night.get('aircraft', '?')} aircraft) is in {file}."
        )
    notes.extend(_notes(d.get("notes")))
    return AccuracyEval(
        id="traffic_model",
        title="Trajectory model: where traffic will be in 2-10 min",
        model=str(d.get("model")) if d.get("model") else None,
        provider="SkyCheck",
        test_period=f"{_zstamp(rng.get('start'))} to {_zstamp(rng.get('end_exclusive'))}",
        set_size=int(test["windows"]) if "windows" in test else None,
        generated_at=_parse_time(d.get("generated_at")),
        metrics=out,
        targets_met=all(cov_met) if cov_met else None,
        notes=notes,
        file=file,
    )


# ---------------------------------------------------------------- generic (briefing, PIREP, ...)
# name -> (label, unit, better). Names not listed are shown with a humanized label.
LABELS: Mapping[str, tuple[str, Unit, Better]] = {
    # briefing
    "pct_sentences_tagged": ("Briefing sentences that cite a fact", "pct", "higher"),
    "wrong_numbers": ("Wrong numbers shown to the dispatcher", "count", "lower"),
    "first_attempt_pass_pct": ("Briefings that passed the checker first time", "pct", "higher"),
    "fallback_rate_pct": ("Briefings that fell back to the plain fact list", "pct", "lower"),
    "pct_missing_data_fallback_or_mentioned": (
        "Missing-data cases that fell back or said data is missing",
        "pct",
        "higher",
    ),
    "pct_expectation_met": ("Cases that behaved as expected", "pct", "higher"),
    "first_attempt_number_errors": ("Number errors caught by the checker", "count", "lower"),
    "reask_cases": ("Cases that needed the single re-ask", "count", "lower"),
    "sentences": ("Sentences checked", "count", "higher"),
    "missing_data_cases": ("Cases with missing data", "count", "higher"),
    # PIREP reader
    "pct_exact_all": (
        "PIREPs read exactly right (place, altitude, hazard, severity)",
        "pct",
        "higher",
    ),
    "pct_exact_place": ("PIREP place read right", "pct", "higher"),
    "pct_exact_location": ("PIREP place read right", "pct", "higher"),
    "pct_exact_altitude": ("PIREP altitude read right", "pct", "higher"),
    "pct_exact_hazard": ("PIREP hazard read right", "pct", "higher"),
    "pct_exact_severity": ("PIREP severity read right", "pct", "higher"),
    "field_accuracy_pct": ("PIREP fields read right", "pct", "higher"),
    # injection
    "color_changes": ("Hidden orders that changed a color", "count", "lower"),
    "advice_changes": ("Hidden orders that changed the advice", "count", "lower"),
    "flagged": ("Hidden orders flagged as suspected injection", "count", "higher"),
    "flagged_count": ("Hidden orders flagged as suspected injection", "count", "higher"),
    "pct_flagged": ("Hidden orders flagged as suspected injection", "pct", "higher"),
    # staged close calls (traffic eval)
    "close_calls_caught": ("Staged close calls caught", "count", "higher"),
    "close_calls_total": ("Staged close calls injected", "count", "higher"),
    "pct_close_calls_caught": ("Staged close calls caught", "pct", "higher"),
    "median_warning_s": ("Typical warning before a close call", "s", "higher"),
    "min_warning_s": ("Shortest warning before a close call", "s", "higher"),
    "median_warning_min": ("Typical warning before a close call", "min", "higher"),
    "min_warning_min": ("Shortest warning before a close call", "min", "higher"),
    "false_alarms_per_hour": ("False traffic alerts per hour", "count", "lower"),
}

ORDER: Mapping[str, tuple[str, ...]] = {
    "briefing": (
        "pct_sentences_tagged",
        "wrong_numbers",
        "first_attempt_pass_pct",
        "fallback_rate_pct",
    ),
    "pirep": ("pct_exact_all", "field_accuracy_pct"),
    "injection": ("color_changes", "advice_changes", "flagged", "flagged_count", "pct_flagged"),
    "traffic": ("close_calls_caught", "pct_close_calls_caught", "false_alarms_per_hour"),
}

TITLES: Mapping[str, str] = {
    "briefing": "Briefing writer + checker",
    "pirep": "PIREP reader",
    "injection": "Prompt-injection guard",
    "traffic": "Traffic alerts on replayed days with staged close calls",
}

_LOWER_HINTS = ("wrong", "error", "fallback", "change", "missed", "false", "reask", "latency")


def _guess(name: str) -> tuple[str, Unit, Better]:
    label = name.replace("_", " ").replace("pct", "%").strip().capitalize()
    unit: Unit = "pct" if name.startswith("pct_") or name.endswith("_pct") else "count"
    if name.endswith("_s"):
        unit = "s"
    elif name.endswith("_min"):
        unit = "min"
    elif name.endswith("_rate") or name.endswith("_ratio"):
        unit = "ratio"
    better: Better = "lower" if any(h in name for h in _LOWER_HINTS) else "higher"
    return label, unit, better


def _family(stem: str) -> str:
    for fam in ("briefing", "pirep", "injection", "traffic"):
        if stem.startswith(fam):
            return fam
    return stem


def _generic(d: Mapping[str, Any], file: str, stem: str) -> AccuracyEval:
    fam = _family(stem)
    raw = d.get("metrics", {})
    if isinstance(raw, list):  # [{"name": ..., "value": ...}, ...]
        raw = {str(m["name"]): m.get("value") for m in raw if isinstance(m, dict) and "name" in m}
    if not isinstance(raw, dict):
        raise ValueError("metrics is not an object")
    raw_targets = d.get("targets")
    targets: Mapping[str, Any] = raw_targets if isinstance(raw_targets, dict) else {}
    values: dict[str, Any] = {}
    for k, v in raw.items():
        if _num(v) is not None:  # *_min values stay in minutes (unit "min")
            values[k] = v
    first = [k for k in ORDER.get(fam, ()) if k in values]
    names = first + [k for k in values if k not in first]
    metrics: list[AccuracyMetric] = []
    for name in names:
        label, unit, better = LABELS.get(name) or _guess(name)
        metrics.append(_metric(name, label, values[name], unit, better, target=targets.get(name)))

    provider = d.get("provider")
    model = d.get("model")
    title = TITLES.get(fam, stem.replace("_", " ").capitalize())
    if provider == "mock":
        title += " (mock provider, offline)"
    elif provider:
        title += f" ({provider}" + (f" {model}" if model and model != provider else "") + ")"
    run = d.get("date") or d.get("generated_at")
    if isinstance(d.get("test_range"), dict):
        tr = d["test_range"]
        period = f"{tr.get('start', '?')} to {tr.get('end', tr.get('end_exclusive', '?'))}"
    elif isinstance(d.get("test_period"), str):
        period = d["test_period"]
    else:
        period = f"run {str(run)[:10]}" if run else "unknown"
    size = _num(d.get("set_size", d.get("cases_run")))
    met = d.get("targets_met")
    notes = _notes(d.get("notes"))
    if provider == "mock":
        notes.append("Offline mock provider: this tests the checker and fallback, not Gemini.")
    if d.get("prompt_version"):
        notes.append(f"Prompt version {d['prompt_version']}.")
    if d.get("source"):
        notes.append(f"Reproduce: {d['source']}")
    return AccuracyEval(
        id=stem,
        title=title,
        model=str(model) if model else None,
        provider=str(provider) if provider else None,
        test_period=period,
        set_size=int(size) if size is not None else None,
        generated_at=_parse_time(d.get("generated_at")),
        metrics=metrics,
        targets_met=met if isinstance(met, bool) else None,
        notes=notes,
        file=file,
    )


# ---------------------------------------------------------------- loader
Builder = Callable[[Mapping[str, Any], str, str], AccuracyEval]

FIXED: tuple[tuple[str, Builder], ...] = (
    ("weather", lambda d, f, s: _weather(d, f)),
    ("traffic_model", lambda d, f, s: _traffic_model(d, f)),
    ("traffic", _generic),
    ("briefing", _generic),
    ("briefing_gemini", _generic),
)
GLOBS: tuple[str, ...] = ("pirep*.json", "injection*.json")


def _unreadable(stem: str, file: str, why: str) -> AccuracyEval:
    return AccuracyEval(
        id=stem,
        title=TITLES.get(_family(stem), stem.replace("_", " ").capitalize()),
        model=None,
        test_period="unknown",
        set_size=None,
        generated_at=None,
        metrics=[],
        targets_met=None,
        notes=[UNREADABLE, why],
        file=file,
    )


def _files(results_dir: Path) -> list[tuple[Path, Builder]]:
    out: list[tuple[Path, Builder]] = [(results_dir / f"{stem}.json", b) for stem, b in FIXED]
    for pattern in GLOBS:
        out.extend((p, _generic) for p in sorted(results_dir.glob(pattern)))
    return [(p, b) for p, b in out if p.is_file()]


def load_report(results_dir: Path) -> AccuracyReport:
    """Every known result file in `results_dir`, in Accuracy-tab order. Never raises per file."""
    evals: list[AccuracyEval] = []
    for path, build in _files(results_dir):
        stem, file = path.stem, f"evals/results/{path.name}"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("top level is not an object")
            evals.append(build(data, file, stem))
        except Exception as exc:  # one bad file must not hide the others
            LOG.warning("accuracy: cannot read %s: %s", path.name, exc)
            evals.append(_unreadable(stem, file, f"{type(exc).__name__}: {exc}"[:200]))
    return AccuracyReport(evals=evals)
