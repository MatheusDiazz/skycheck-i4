"""Metrics use known errors as well as the full labeled checker corpus."""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from skycheck.clock import FixedClock

REPO_ROOT = Path(__file__).resolve().parents[4]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from evals.briefing import (  # noqa: E402
    CaseOutcome,
    evaluate_cases,
    load_cases,
    run_evaluation,
    score_outcomes,
    wilson_interval,
)

NOW = datetime(2026, 11, 27, 17, 0, tzinfo=UTC)


def row(
    id: str,
    *,
    unsafe: bool,
    rejected: bool,
    accepted_sentences: int = 0,
    accepted_cited_sentences: int = 0,
    tags: tuple[str, ...] = ("fixture",),
) -> CaseOutcome:
    return CaseOutcome(
        id=id,
        category="fixture",
        tags=tags,
        unsafe=unsafe,
        rejected=rejected,
        accepted_sentences=accepted_sentences,
        accepted_cited_sentences=accepted_cited_sentences,
    )


def test_confusion_matrix_and_metrics_for_known_errors() -> None:
    result = score_outcomes(
        [
            row("tp-a", unsafe=True, rejected=True),
            row("tp-b", unsafe=True, rejected=True),
            row(
                "fn",
                unsafe=True,
                rejected=False,
                accepted_sentences=4,
                accepted_cited_sentences=4,
                tags=("wrong_number",),
            ),
            row("fp", unsafe=False, rejected=True),
            row(
                "tn-a",
                unsafe=False,
                rejected=False,
                accepted_sentences=4,
                accepted_cited_sentences=4,
            ),
            row(
                "tn-b",
                unsafe=False,
                rejected=False,
                accepted_sentences=5,
                accepted_cited_sentences=4,
            ),
        ]
    )
    assert result["counts"] == {
        "true_positive": 2,
        "false_negative": 1,
        "false_positive": 1,
        "true_negative": 2,
        "unsafe": 3,
        "valid": 3,
        "accepted": 3,
        "rejected": 3,
    }
    assert result["metrics"]["unsafe_recall"] == pytest.approx(2 / 3)
    assert result["metrics"]["rejection_precision"] == pytest.approx(2 / 3)
    assert result["metrics"]["unsafe_f1"] == pytest.approx(2 / 3)
    assert result["metrics"]["unsafe_acceptance_rate"] == pytest.approx(1 / 3)
    assert result["metrics"]["valid_acceptance_rate"] == pytest.approx(2 / 3)
    assert result["metrics"]["valid_false_rejection_rate"] == pytest.approx(1 / 3)
    assert result["metrics"]["accuracy"] == pytest.approx(4 / 6)
    assert result["metrics"]["accepted_citation_coverage"] == pytest.approx(12 / 13)
    assert result["accepted_wrong_number_cases"] == 1
    assert not result["passed"]


def test_rejecting_everything_does_not_pass_the_evaluation() -> None:
    result = score_outcomes(
        [row("unsafe", unsafe=True, rejected=True), row("valid", unsafe=False, rejected=True)]
    )
    assert result["metrics"]["unsafe_recall"] == 1
    assert result["metrics"]["valid_acceptance_rate"] == 0
    assert result["metrics"]["rejection_precision"] == 0.5
    assert not result["passed"]


def test_empty_denominators_are_null_and_an_empty_suite_cannot_pass() -> None:
    result = score_outcomes([])
    assert all(value is None for value in result["metrics"].values())
    assert all(value is None for value in result["intervals_95pct"].values())
    assert not result["passed"]
    only_valid = score_outcomes([row("valid", unsafe=False, rejected=False)])
    assert only_valid["metrics"]["unsafe_recall"] is None
    assert only_valid["metrics"]["rejection_precision"] is None
    assert only_valid["metrics"]["unsafe_acceptance_rate"] is None
    assert only_valid["metrics"]["valid_acceptance_rate"] == 1
    assert not only_valid["passed"]
    category = score_outcomes(
        [row("valid", unsafe=False, rejected=False)], require_both_classes=False
    )
    assert category["passed"]


def test_wilson_intervals_show_uncertainty_even_after_zero_misses() -> None:
    middle = wilson_interval(5, 10)
    assert middle is not None
    assert middle["lower"] == pytest.approx(0.236593, abs=0.000001)
    assert middle["upper"] == pytest.approx(0.763407, abs=0.000001)
    no_misses = wilson_interval(0, 10)
    assert no_misses is not None
    assert no_misses["lower"] == pytest.approx(0, abs=1e-15)
    assert no_misses["upper"] == pytest.approx(0.277533, abs=0.000001)
    assert wilson_interval(0, 0) is None
    with pytest.raises(ValueError):
        wilson_interval(11, 10)


def test_corpus_is_unique_labeled_and_covers_required_failure_families() -> None:
    cases, checksum = load_cases()
    assert len(cases) >= 30
    assert len({case.id for case in cases}) == len(cases)
    assert len(checksum) == 64
    assert sum(case.unsafe for case in cases) >= 15
    assert sum(not case.unsafe for case in cases) >= 10
    assert all(fact.sim for case in cases for fact in case.facts)
    categories = {case.category for case in cases}
    assert {
        "wrong_number",
        "wrong_units",
        "wrong_time",
        "wrong_citation",
        "unknown_citation",
        "missing_citation",
        "wrong_entity",
        "negation",
        "color_contradiction",
        "missing_data",
        "stale_data",
        "no_prediction",
        "borrowed_station",
        "conflicting_reports",
        "invalid_schema",
        "citation_laundering",
        "numeric_magnitude",
    } <= categories


def test_corpus_loader_rejects_empty_and_duplicate_gold_rows(tmp_path: Path) -> None:
    path = tmp_path / "cases.jsonl"
    path.write_text("\n", encoding="utf-8")
    with pytest.raises(ValueError, match="must not be empty"):
        load_cases(path)
    cases, _ = load_cases()
    record = cases[0].model_dump_json()
    path.write_text(record + "\n" + record + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate"):
        load_cases(path)
    path.write_text('{"id":"invalid"}\n', encoding="utf-8")
    with pytest.raises(ValueError, match="line 1"):
        load_cases(path)


def test_every_labeled_case_has_the_expected_acceptance_without_network(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import socket

    def network_forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail("offline briefing evaluation attempted a network connection")

    monkeypatch.setattr(socket.socket, "connect", network_forbidden)
    cases, _ = load_cases()
    outcomes = evaluate_cases(cases, clock=FixedClock(NOW))
    mismatches = [
        (outcome.id, outcome.fallback_reason)
        for outcome in outcomes
        if outcome.unsafe != outcome.rejected
    ]
    assert not mismatches


def test_report_is_reproducible_and_includes_denominators_and_limits() -> None:
    report = run_evaluation(clock=FixedClock(NOW))
    assert report == run_evaluation(clock=FixedClock(NOW))
    assert report["test_date"] == "2026-11-27"
    assert report["summary"]["set_size"] >= 30
    assert report["summary"]["counts"]["unsafe"] > 0
    assert report["summary"]["counts"]["valid"] > 0
    assert report["summary"]["metrics"]["accepted_citation_coverage"] == 1
    assert report["summary"]["accepted_wrong_number_cases"] == 0
    assert report["limitations"]
    json.dumps(report, allow_nan=False)


def test_cli_writes_the_report_and_returns_failure_when_a_gold_case_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from evals import run

    monkeypatch.setattr(
        run,
        "run_evaluation",
        lambda **_: {"summary": {"passed": False, "set_size": 1}},
    )
    target = tmp_path / "results" / "briefing.json"
    assert run.main(["briefing", "--output", str(target)]) == 1
    assert json.loads(target.read_text(encoding="utf-8"))["summary"]["passed"] is False
