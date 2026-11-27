"""Evaluate the weather model on the held-out test split (June-October 2026).

    uv run --project services/api python -m models.weather.evaluate [--data PATH|gs://...]

Writes `evals/results/weather.json`. Per lead time, for the model and the two baselines:

* missed-danger rate = FN / actual positives (rows that really were below limits);
* false-alarm ratio  = FP / predicted positives ("of the warnings, how many were wrong");
* false-alarm rate   = FP / actual negatives ("of the fine hours, how many got a warning");
* Brier score, 10 equal-width reliability bins, base rate and set sizes.

The operating threshold is the product's YELLOW cut P_BELOW_YELLOW (p > 0.30), fixed in
`core/thresholds.py` before any test data was seen; P_BELOW_RED (p > 0.60) is reported too.
The test split is used for nothing but these numbers.

Baselines:
* persistence: "it stays the same" -- p = 1 if the state at t is below limits, else 0. If
  the state at t is unknown (stale / missing vis or sky) it counts as below limits, like the
  live rule 2 (unknown is red). This makes persistence *harder* to beat on missed danger.
* climatology: below-limits rate in the TRAIN split by station x local target hour x month
  (falls back to station x month, then station, when a cell has < 30 rows).
"""

from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
from sklearn.metrics import roc_auc_score

from models.weather.dataset import LEADS_H, SPLITS, Dataset, load_all
from models.weather.train import ARTIFACTS, VERSION
from skycheck.core.thresholds import P_BELOW_RED, P_BELOW_YELLOW
from skycheck.ml.weather_model import WeatherModel

REPO_ROOT = Path(__file__).resolve().parents[2]
OUT = REPO_ROOT / "evals" / "results" / "weather.json"
LOCAL = ZoneInfo("America/New_York")
CLIM_MIN_ROWS = 30


def _confusion(y: np.ndarray, pred: np.ndarray) -> dict[str, Any]:
    y = y.astype(bool)
    pred = pred.astype(bool)
    tp = int(np.sum(y & pred))
    fn = int(np.sum(y & ~pred))
    fp = int(np.sum(~y & pred))
    tn = int(np.sum(~y & ~pred))
    pos, neg, ppos = tp + fn, fp + tn, tp + fp
    return {
        "missed_danger_rate": fn / pos if pos else None,
        "false_alarm_ratio": fp / ppos if ppos else None,
        "false_alarm_rate": fp / neg if neg else None,
        "tp": tp,
        "fn": fn,
        "fp": fp,
        "tn": tn,
    }


def _reliability(y: np.ndarray, p: np.ndarray, bins: int = 10) -> list[dict[str, Any]]:
    edges = np.linspace(0, 1, bins + 1)
    idx = np.clip(np.digitize(p, edges[1:-1], right=False), 0, bins - 1)
    out = []
    for b in range(bins):
        m = idx == b
        n = int(m.sum())
        out.append(
            {
                "bin": [round(float(edges[b]), 2), round(float(edges[b + 1]), 2)],
                "n": n,
                "mean_predicted": float(p[m].mean()) if n else None,
                "observed_rate": float(y[m].mean()) if n else None,
            }
        )
    return out


def _scores(y: np.ndarray, p: np.ndarray, *, reliability: bool = True) -> dict[str, Any]:
    res: dict[str, Any] = {
        "n": int(len(y)),
        "positives": int(y.sum()),
        "base_rate": float(y.mean()) if len(y) else None,
        "brier": float(np.mean((p - y) ** 2)) if len(y) else None,
        "auc": float(roc_auc_score(y, p)) if 0 < y.sum() < len(y) else None,
        f"at_{P_BELOW_YELLOW.value:.2f}": _confusion(y, p > P_BELOW_YELLOW.value),
        f"at_{P_BELOW_RED.value:.2f}": _confusion(y, p > P_BELOW_RED.value),
    }
    if reliability:
        res["reliability_bins"] = _reliability(y, p)
    return res


def _local_keys(ds: Dataset) -> tuple[np.ndarray, np.ndarray]:
    hours = np.empty(len(ds.y), dtype=np.int16)
    months = np.empty(len(ds.y), dtype=np.int16)
    for i, (t, lead) in enumerate(zip(ds.issue_time, ds.lead_h, strict=True)):
        target = datetime.fromtimestamp(float(t), tz=UTC) + timedelta(hours=float(lead))
        loc = target.astimezone(LOCAL)
        hours[i] = loc.hour
        months[i] = loc.month
    return hours, months


def climatology(train: Dataset, test: Dataset) -> np.ndarray:
    th, tm = _local_keys(train)
    eh, em = _local_keys(test)
    stats: dict[tuple[Any, ...], list[float]] = {}
    for s, h, m, y in zip(train.station, th, tm, train.y, strict=True):
        for key in ((s, int(h), int(m)), (s, int(m)), (s,)):
            acc = stats.setdefault(key, [0.0, 0.0])
            acc[0] += float(y)
            acc[1] += 1.0
    overall = float(train.y.mean())
    out = np.empty(len(test.y))
    for i, (s, h, m) in enumerate(zip(test.station, eh, em, strict=True)):
        for key in ((s, int(h), int(m)), (s, int(m)), (s,)):
            acc = stats.get(key)
            if acc and acc[1] >= CLIM_MIN_ROWS:
                out[i] = acc[0] / acc[1]
                break
        else:
            out[i] = overall
    return out


def _val_matched_threshold(y: np.ndarray, p: np.ndarray, pers: np.ndarray) -> float | None:
    """Highest cut in 0.01 steps where the model's val missed danger <= persistence's."""
    pos = y.astype(bool)
    if not pos.any():
        return None
    md_pers = float(np.mean(~pers[pos].astype(bool)))
    for tau in np.round(np.arange(0.99, 0.0, -0.01), 2):
        if float(np.mean(~(p[pos] > tau))) <= md_pers:
            return float(tau)
    return None


def _range(ds: Dataset) -> dict[str, Any]:
    iss = ds.issue_time
    return {
        "issue_time_first": datetime.fromtimestamp(float(iss.min()), tz=UTC).isoformat(),
        "issue_time_last": datetime.fromtimestamp(float(iss.max()), tz=UTC).isoformat(),
    }


def _md(block: dict[str, Any]) -> float | None:
    v = block[f"at_{P_BELOW_YELLOW.value:.2f}"]["missed_danger_rate"]
    return None if v is None else float(v)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--data", default=None)
    ap.add_argument("--artifact", type=Path, default=ARTIFACTS / f"weather-v{VERSION}")
    ap.add_argument("--out", type=Path, default=OUT)
    args = ap.parse_args(argv)

    model = WeatherModel.load(args.artifact)
    hist, sets = load_all(args.data)
    if hist.sha256 != model.meta["data"]["sha256"]:
        raise SystemExit("data hash differs from the one the model was trained on")
    train, val, test = sets["train"], sets["val"], sets["test"]
    p_test = model.predict_matrix(test.X)
    p_val = model.predict_matrix(val.X)
    p_clim = climatology(train, test)

    by_lead: dict[str, Any] = {}
    base: dict[str, dict[str, Any]] = {
        "persistence": {},
        "persistence_unknown_as_fine": {},
        "climatology": {},
        "model_or_persistence": {},
    }
    val_matched: dict[str, Any] = {}
    val_by_lead: dict[str, Any] = {}
    beats: dict[str, bool | None] = {}
    for lead in LEADS_H:
        m = test.lead_h == lead
        y = test.y[m].astype(np.float64)
        key = f"{lead}h"
        by_lead[key] = _scores(y, p_test[m]) | {
            "excluded_unknown_label": int(test.excluded_unknown_label.get(lead, 0)),
        }
        pers = _scores(y, test.persistence[m].astype(np.float64), reliability=False)
        pers["state_unknown_counted_positive"] = int(test.persistence_unknown[m].sum())
        base["persistence"][key] = pers
        known_pers = (test.persistence[m] & (1 - test.persistence_unknown[m])).astype(np.float64)
        base["persistence_unknown_as_fine"][key] = _scores(y, known_pers, reliability=False)
        base["climatology"][key] = _scores(y, p_clim[m])
        # The rule-3 combination: max(model, persistence) -- what the cycle gets if it keeps
        # the current-observation rules at future ETAs and adds the prediction on top.
        combo = np.maximum(p_test[m], test.persistence[m].astype(np.float64))
        base["model_or_persistence"][key] = _scores(y, combo, reliability=False)
        vm = val.lead_h == lead
        yv = val.y[vm].astype(np.float64)
        val_by_lead[key] = _scores(yv, p_val[vm], reliability=False)
        md_model, md_pers = _md(by_lead[key]), _md(pers)
        beats[key] = None if md_model is None or md_pers is None else md_model < md_pers
        # Diagnostic only (does not change the product threshold): the highest cut, chosen
        # on VALIDATION, at which the model's missed danger <= persistence's; then on test.
        tau = _val_matched_threshold(yv, p_val[vm], val.persistence[vm])
        if tau is not None:
            val_matched[key] = {
                "threshold_chosen_on_val": tau,
                "test": _confusion(y, p_test[m] > tau),
                "test_persistence": pers[f"at_{P_BELOW_YELLOW.value:.2f}"],
            }
        else:
            val_matched[key] = {"threshold_chosen_on_val": None}

    # Per-station test breakdown at the operating threshold (all leads pooled).
    per_station = {}
    for s in sorted(set(test.station.tolist())):
        sm = test.station == s
        per_station[s] = _scores(test.y[sm].astype(np.float64), p_test[sm], reliability=False)

    notes = [
        f"Operating threshold = P_BELOW_YELLOW ({P_BELOW_YELLOW.value}, source "
        f"'{P_BELOW_YELLOW.source}'): a segment turns yellow when p > it. It was fixed in "
        "core/thresholds.py and not tuned. P_BELOW_RED is also reported.",
        "Validation (Apr-May 2026) was used only for early stopping; the test split "
        "(Jun-Oct 2026, storm season) for nothing but these numbers.",
        "Label = below limits at t+lead from core/thresholds.py (vis < VIS_MIN, ceiling < "
        "CEIL_MIN, TS or VCTS), using the newest report within METAR_MAX_AGE. Rows whose "
        "state is unknown (stale, or vis/sky missing) are excluded; counts per lead are in "
        "excluded_unknown_label. KBOW's summer AUTO outages fall in this bucket.",
        "Persistence counts an unknown current state as positive (rule 2: unknown is red); "
        "baselines.persistence_unknown_as_fine shows the other convention.",
        "baselines.model_or_persistence = max(model p, persistence): the rule-3 combination "
        "the cycle gets if current-observation rules keep applying at future ETAs. It was "
        "added after the first test run as a system-level diagnostic; nothing was tuned.",
        "val_matched_threshold_diagnostic: the highest cut chosen on VALIDATION where the "
        "model's missed danger <= persistence's, then scored on test. It is NOT the product "
        "threshold (that is P_BELOW_YELLOW in core/thresholds.py and was not changed).",
        "No TAF hints: the IEM history has no TAFs, so v1 uses METAR-only features.",
        "Lead 0 h is a nowcast: the state at t is already in the features, so it is close "
        "to perfect by construction (persistence is too).",
    ]
    for key, ok in beats.items():
        if ok is False:
            notes.append(
                f"HONEST RESULT: at lead {key} the model's missed-danger rate at the operating "
                f"threshold ({_md(by_lead[key]):.3f}) does NOT beat persistence "
                f"({_md(base['persistence'][key]):.3f}). Per the ship rule, the model must not "
                "be presented as safer than persistence at this lead."
            )
        elif ok:
            notes.append(
                f"Lead {key}: model missed-danger {_md(by_lead[key]):.3f} beats persistence "
                f"{_md(base['persistence'][key]):.3f} at the operating threshold."
            )

    result = {
        "model": model.model_id,
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),  # noqa: TID251
        "data_sha256": hist.sha256,
        "test_range": {
            "start": SPLITS["test"][0].date().isoformat(),
            "end_exclusive": SPLITS["test"][1].date().isoformat(),
            "split_on": "target time (t + lead)",
            **_range(test),
        },
        "train_range": {
            "start": SPLITS["train"][0].date().isoformat(),
            "end_exclusive": SPLITS["train"][1].date().isoformat(),
        },
        "val_range": {
            "start": SPLITS["val"][0].date().isoformat(),
            "end_exclusive": SPLITS["val"][1].date().isoformat(),
        },
        "set_sizes": {k: int(len(v.y)) for k, v in sets.items()},
        "set_sizes_by_lead": {
            k: {f"{lead}h": int(np.sum(v.lead_h == lead)) for lead in LEADS_H}
            for k, v in sets.items()
        },
        "operating_threshold": {
            "name": "P_BELOW_YELLOW",
            "value": P_BELOW_YELLOW.value,
            "source": P_BELOW_YELLOW.source,
            "rule": "p > value",
        },
        "red_threshold": {
            "name": "P_BELOW_RED",
            "value": P_BELOW_RED.value,
            "source": P_BELOW_RED.source,
        },
        "beats_persistence_missed_danger": beats,
        "ship_rule_met": bool(all(v for k, v in beats.items() if k != "0h")),
        "val_matched_threshold_diagnostic": val_matched,
        "metrics_by_lead": by_lead,
        "baselines": base,
        "validation_by_lead": val_by_lead,
        "test_by_station": per_station,
        "notes": notes,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, indent=2) + "\n")
    print(f"wrote {args.out}")
    print(
        f"{'lead':>4} {'model MD':>9} {'pers MD':>8} {'clim MD':>8} {'model FAR':>9} "
        f"{'pers FAR':>8} {'Brier m/p/c':>22} base"
    )
    for lead in LEADS_H:
        k = f"{lead}h"
        a = f"at_{P_BELOW_YELLOW.value:.2f}"
        mm, pp, cc = by_lead[k], base["persistence"][k], base["climatology"][k]
        print(
            f"{k:>4} {mm[a]['missed_danger_rate']:9.3f} {pp[a]['missed_danger_rate']:8.3f} "
            f"{cc[a]['missed_danger_rate']:8.3f} {mm[a]['false_alarm_ratio'] or 0:9.3f} "
            f"{pp[a]['false_alarm_ratio'] or 0:8.3f} "
            f"{mm['brier']:.4f}/{pp['brier']:.4f}/{cc['brier']:.4f} {mm['base_rate']:.3f}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
