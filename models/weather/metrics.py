"""Binary forecast metrics with unsafe/below-limits weather as the positive class.

The confusion matrix counts a prediction as positive strictly when ``p > threshold``,
matching the deterministic caution rule. Missed danger is the false-negative rate;
false alarm means false-positive rate, while false discovery is reported separately.
Undefined denominators remain ``None`` and are never described as perfect results.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from numbers import Integral, Real
from typing import Any

_RELIABILITY_BIN_COUNT = 10
_WILSON_Z = 1.959963984540054


def _ratio(numerator: int | float, denominator: int) -> float | None:
    return numerator / denominator if denominator else None


def wilson_interval(successes: int, total: int) -> dict[str, float] | None:
    """Two-sided 95% Wilson score interval for a binomial sample proportion."""
    if (
        isinstance(successes, bool)
        or isinstance(total, bool)
        or not isinstance(successes, int)
        or not isinstance(total, int)
        or not 0 <= successes <= total
    ):
        raise ValueError("require integer 0 <= successes <= total")
    if total == 0:
        return None
    proportion = successes / total
    squared_z = _WILSON_Z * _WILSON_Z
    scale = 1 + squared_z / total
    center = (proportion + squared_z / (2 * total)) / scale
    half_width = (
        _WILSON_Z
        * math.sqrt(proportion * (1 - proportion) / total + squared_z / (4 * total * total))
        / scale
    )
    return {"lower": max(0.0, center - half_width), "upper": min(1.0, center + half_width)}


def _probability(value: object, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, Real):
        raise ValueError(f"{label} must be a finite numeric probability")
    try:
        number = float(value)
    except OverflowError:
        raise ValueError(f"{label} must be between zero and one") from None
    if not math.isfinite(number) or not 0 <= number <= 1:
        raise ValueError(f"{label} must be between zero and one")
    return number


def binary_metrics(
    labels: Sequence[int], probabilities: Sequence[float], *, threshold: float
) -> dict[str, Any]:
    """Score aligned known binary labels and probabilities without fitting anything.

    ``1`` means known below-limits weather; ``0`` means known within-limits weather.
    Unknown/missing ground truth must be excluded upstream and counted in coverage
    metadata, not encoded as zero. Label coercion is deliberately rejected, including
    booleans, strings and noninteger probabilities masquerading as labels.

    Reliability bins are [0,.1), [.1,.2), ..., [.9,1], independent of the decision
    threshold. Empty bins have unknown mean/event frequency. Brier and ECE use all
    aligned examples, not just classified positive predictions.
    """
    cutoff = _probability(threshold, "threshold")
    if len(labels) != len(probabilities):
        raise ValueError("labels and probabilities must have identical lengths")
    truth: list[int] = []
    for value in labels:
        # numbers.Integral accepts numpy integer labels without requiring numpy.
        if isinstance(value, bool) or not isinstance(value, Integral) or value not in (0, 1):
            raise ValueError("labels must be integer zero or one")
        truth.append(int(value))
    scores = [_probability(value, "prediction") for value in probabilities]
    predicted = [score > cutoff for score in scores]
    tp = sum(label == 1 and positive for label, positive in zip(truth, predicted, strict=True))
    fn = sum(label == 1 and not positive for label, positive in zip(truth, predicted, strict=True))
    fp = sum(label == 0 and positive for label, positive in zip(truth, predicted, strict=True))
    tn = sum(label == 0 and not positive for label, positive in zip(truth, predicted, strict=True))
    size = len(truth)
    bins: list[dict[str, Any]] = []
    calibration_error_terms: list[float] = []
    for index in range(_RELIABILITY_BIN_COUNT):
        lower = index / _RELIABILITY_BIN_COUNT
        upper = (index + 1) / _RELIABILITY_BIN_COUNT
        members = [
            (label, score)
            for label, score in zip(truth, scores, strict=True)
            if min(int(score * _RELIABILITY_BIN_COUNT), _RELIABILITY_BIN_COUNT - 1) == index
        ]
        count = len(members)
        mean_probability = math.fsum(score for _, score in members) / count if count else None
        event_rate = sum(label for label, _ in members) / count if count else None
        if mean_probability is not None and event_rate is not None:
            calibration_error_terms.append(count * abs(mean_probability - event_rate))
        bins.append(
            {
                "lower": lower,
                "upper": upper,
                "upper_inclusive": index == _RELIABILITY_BIN_COUNT - 1,
                "count": count,
                "mean_probability": mean_probability,
                "event_rate": event_rate,
            }
        )
    return {
        "set_size": size,
        "threshold": cutoff,
        "decision_rule": "probability > threshold",
        "positive_class": "known_below_limits_weather",
        "counts": {
            "true_positive": tp,
            "false_negative": fn,
            "false_positive": fp,
            "true_negative": tn,
            "positive": tp + fn,
            "negative": fp + tn,
            "predicted_positive": tp + fp,
            "predicted_negative": fn + tn,
        },
        "metrics": {
            "recall": _ratio(tp, tp + fn),
            "precision": _ratio(tp, tp + fp),
            "f1": _ratio(2 * tp, 2 * tp + fp + fn),
            "missed_danger_rate": _ratio(fn, tp + fn),
            "false_alarm_rate": _ratio(fp, fp + tn),
            "false_discovery_rate": _ratio(fp, tp + fp),
            "specificity": _ratio(tn, tn + fp),
            "accuracy": _ratio(tp + tn, size),
            "brier_score": (
                math.fsum((score - label) ** 2 for label, score in zip(truth, scores, strict=True))
                / size
                if size
                else None
            ),
            "expected_calibration_error": math.fsum(calibration_error_terms) / size
            if size
            else None,
        },
        "reliability_bins": bins,
        "intervals_95pct": {
            "recall": wilson_interval(tp, tp + fn),
            "missed_danger_rate": wilson_interval(fn, tp + fn),
            "false_alarm_rate": wilson_interval(fp, fp + tn),
        },
    }
