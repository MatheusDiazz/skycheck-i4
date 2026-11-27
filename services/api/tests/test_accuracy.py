"""skycheck/accuracy.py: Accuracy tab data from evals/results/*.json (M9)."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from skycheck.accuracy import ADR_0007_NOTE, UNREADABLE, load_report
from skycheck.contracts import AccuracyEval

RESULTS = Path(__file__).resolve().parents[3] / "evals" / "results"


def by_id(evals: list[AccuracyEval]) -> dict[str, AccuracyEval]:
    return {e.id: e for e in evals}


@pytest.fixture(scope="module")
def committed() -> dict[str, AccuracyEval]:
    return by_id(load_report(RESULTS).evals)


def test_committed_files_all_load(committed: dict[str, AccuracyEval]) -> None:
    present = {p.stem for p in RESULTS.glob("*.json")}
    assert {"weather", "traffic_model", "briefing", "briefing_gemini"} <= present
    for stem in present & {"weather", "traffic_model", "briefing", "briefing_gemini"}:
        assert UNREADABLE not in committed[stem].notes, stem
        assert committed[stem].metrics
        assert committed[stem].file == f"evals/results/{stem}.json"


def test_weather_missed_danger_first(committed: dict[str, AccuracyEval]) -> None:
    w = committed["weather"]
    raw = json.loads((RESULTS / "weather.json").read_text())
    assert w.test_period == "2026-06-01 to 2026-10-31"
    assert w.set_size == raw["set_sizes"]["test"]
    assert w.generated_at is not None and w.model == raw["model"]
    leads = len(raw["metrics_by_lead"])
    first = w.metrics[: 2 * leads]
    assert all(m.name.startswith("missed_danger_rate") for m in first)
    assert w.metrics[0].name.startswith("missed_danger_rate")
    m1 = next(m for m in w.metrics if m.name == "missed_danger_rate_model_only_1h")
    assert m1.value == pytest.approx(raw["metrics_by_lead"]["1h"]["at_0.30"]["missed_danger_rate"])
    assert m1.baseline == pytest.approx(
        raw["baselines"]["persistence"]["1h"]["at_0.30"]["missed_danger_rate"]
    )
    assert m1.better == "lower" and m1.baseline_label and "persistence" in m1.baseline_label
    names = [m.name for m in w.metrics]
    assert names.index("false_alarm_rate_1h") > names.index("missed_danger_rate_3h")
    assert names.index("brier_1h") > names.index("false_alarm_rate_3h")
    assert w.targets_met is raw["ship_rule_met"]
    if raw["ship_rule_met"] is False:
        assert w.notes[0] == ADR_0007_NOTE and "ADR 0007" in w.notes[0]
        assert m1.met is False  # honest: the model alone does not beat persistence at +1 h


def test_traffic_model_vs_dead_reckoning(committed: dict[str, AccuracyEval]) -> None:
    t = committed["traffic_model"]
    raw = json.loads((RESULTS / "traffic_model.json").read_text())
    assert t.set_size == raw["test"]["windows"]
    assert t.test_period.startswith("2026-06-18 17:00Z")
    names = {m.name for m in t.metrics}
    for h in ("2min", "6min", "10min"):
        assert {f"median_error_mi_{h}", f"coverage_{h}"} <= names
    m = next(m for m in t.metrics if m.name == "median_error_mi_10min")
    assert m.unit == "mi" and m.baseline == pytest.approx(
        raw["test"]["metrics"]["10min"]["dead_reckoning"]["median_error_mi"]
    )
    cov = next(m for m in t.metrics if m.name == "coverage_2min")
    assert cov.target == pytest.approx(0.9)


def test_briefings(committed: dict[str, AccuracyEval]) -> None:
    for stem in ("briefing", "briefing_gemini"):
        b = committed[stem]
        raw = json.loads((RESULTS / f"{stem}.json").read_text())
        assert [m.name for m in b.metrics[:4]] == [
            "pct_sentences_tagged",
            "wrong_numbers",
            "first_attempt_pass_pct",
            "fallback_rate_pct",
        ]
        assert b.provider == raw["provider"] and b.model == raw["model"]
        assert b.set_size == raw["set_size"] and b.test_period == f"run {raw['date']}"
        wrong = b.metrics[1]
        assert wrong.target == 0 and wrong.better == "lower" and wrong.met is (wrong.value == 0)
    assert "mock" in committed["briefing"].title
    assert "gemini" in committed["briefing_gemini"].title


def test_order_and_missing_files_skipped(tmp_path: Path) -> None:
    shutil.copy(RESULTS / "briefing.json", tmp_path / "briefing.json")
    shutil.copy(RESULTS / "weather.json", tmp_path / "weather.json")
    (tmp_path / "unrelated.json").write_text("{}")
    ids = [e.id for e in load_report(tmp_path).evals]
    assert ids == ["weather", "briefing"]
    assert load_report(tmp_path / "nope").evals == []


@pytest.mark.parametrize(
    ("name", "content"),
    [
        ("weather.json", "{not json"),
        ("weather.json", "[1, 2]"),
        ("weather.json", '{"model": "x"}'),  # missing metrics_by_lead
        ("traffic_model.json", '{"test": {}}'),
        ("briefing.json", '{"metrics": 5}'),
    ],
)
def test_broken_file_is_noted_not_raised(tmp_path: Path, name: str, content: str) -> None:
    (tmp_path / name).write_text(content)
    shutil.copy(RESULTS / "briefing_gemini.json", tmp_path / "briefing_gemini.json")
    evals = by_id(load_report(tmp_path).evals)
    bad = evals[name.removesuffix(".json")]
    assert bad.notes[0] == UNREADABLE and bad.metrics == [] and bad.targets_met is None
    assert UNREADABLE not in evals["briefing_gemini"].notes  # the others still load


def test_pirep_injection_and_traffic_shapes(tmp_path: Path) -> None:
    (tmp_path / "pirep.json").write_text(
        json.dumps(
            {
                "date": "2026-11-28",
                "set_size": 50,
                "provider": "gemini",
                "model": "gemini-3.5-flash-lite",
                "targets": {"pct_exact_all": 90},
                "metrics": {"pct_exact_hazard": 96.0, "pct_exact_all": 88.0, "odd_flag": True},
                "targets_met": False,
                "notes": "two altitude misses",
            }
        )
    )
    (tmp_path / "injection.json").write_text(
        json.dumps(
            {
                "generated_at": "2026-11-28T10:00:00Z",
                "set_size": 10,
                "metrics": [
                    {"name": "flagged", "value": 10},
                    {"name": "color_changes", "value": 0},
                ],
                "targets": {"color_changes": 0, "flagged": 10},
            }
        )
    )
    (tmp_path / "traffic.json").write_text(
        json.dumps(
            {
                "test_range": {"start": "2026-06-18", "end": "2026-06-21"},
                "set_size": 12,
                "metrics": {
                    "close_calls_caught": 12,
                    "median_warning_min": 4.5,
                    "false_alarms_per_hour": 0.8,
                    "new_metric_ratio": 0.5,
                },
            }
        )
    )
    evals = by_id(load_report(tmp_path).evals)
    assert list(evals) == ["traffic", "pirep", "injection"]
    p = evals["pirep"]
    assert p.metrics[0].name == "pct_exact_all" and p.metrics[0].met is False
    assert "odd_flag" not in {m.name for m in p.metrics}
    assert p.notes == ["two altitude misses"] and p.targets_met is False
    i = evals["injection"]
    assert [m.name for m in i.metrics] == ["color_changes", "flagged"]
    assert all(m.met for m in i.metrics) and i.generated_at is not None
    assert i.test_period == "run 2026-11-28"
    t = evals["traffic"]
    assert t.test_period == "2026-06-18 to 2026-06-21"
    warn = next(m for m in t.metrics if m.name == "median_warning_min")
    assert warn.value == pytest.approx(4.5) and warn.unit == "min"
    new = next(m for m in t.metrics if m.name == "new_metric_ratio")
    assert new.unit == "ratio" and new.label


def test_weather_without_system_baseline(tmp_path: Path) -> None:
    raw = json.loads((RESULTS / "weather.json").read_text())
    raw["baselines"].pop("model_or_persistence")
    raw["ship_rule_met"] = True
    raw.pop("generated_at")
    (tmp_path / "weather.json").write_text(json.dumps(raw))
    w = load_report(tmp_path).evals[0]
    assert w.metrics[0].name == "missed_danger_rate_model_only_0h"
    assert ADR_0007_NOTE not in w.notes and w.generated_at is None
    assert "model alone" in next(m for m in w.metrics if m.name == "false_alarm_rate_1h").label
