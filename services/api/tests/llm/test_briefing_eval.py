"""The briefing eval set and runner (offline with the mock; one network test for Gemini)."""

from __future__ import annotations

from pathlib import Path

import pytest

from evals import briefing as E
from evals import run as R
from skycheck.llm import briefing as B
from skycheck.llm.gemini import GeminiProvider
from tests.llm.test_gemini_network import _settings_with_key


def test_case_set_covers_the_required_situations() -> None:
    cases = E.load_cases()
    assert len(cases) == 30
    assert len({c["id"] for c in cases}) == 30
    tags = {t for c in cases for t in c["tags"]}
    for needed in (
        "green",
        "yellow",
        "red",
        "no_data",
        "no_prediction",
        "borrowed",
        "ts",
        "pirep",
        "conflict",
        "fractions",
        "commas",
        "times",
    ):
        assert needed in tags, needed
    assert sum(c["data_missing"] for c in cases) >= 5
    assert {c["expect"] for c in cases} == {"pass", "fallback_required"}


def test_mock_run_meets_targets() -> None:
    res = E.run(provider=B.mock_provider(), out=None)
    m = res["metrics"]
    assert res["targets_met"], m
    assert res["set_size"] == res["cases_run"] == 30
    assert m["pct_sentences_tagged"] == 100.0
    assert m["wrong_numbers"] == 0
    assert m["pct_missing_data_fallback_or_mentioned"] == 100.0
    assert m["pct_expectation_met"] == 100.0


def test_a_lying_model_only_ever_produces_fallbacks() -> None:
    res = E.run(provider=B.mock_provider(bad_mode="wrong_numbers"), out=None)
    assert all(r["fallback"] for r in res["cases"])
    assert res["metrics"]["wrong_numbers"] == 0
    assert res["metrics"]["first_attempt_number_errors"] > 0


def test_cli_writes_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    out = tmp_path / "briefing.json"
    assert R.main(["briefing", "--limit", "3", "--out", str(out)]) == 0
    assert '"cases_run": 3' in out.read_text()


@pytest.mark.network
def test_briefing_eval_against_real_gemini(tmp_path: Path) -> None:
    settings = _settings_with_key()
    if settings is None or settings.gemini_api_key is None:
        pytest.skip("GEMINI_API_KEY not set")
    provider = GeminiProvider(api_key=settings.gemini_api_key.get_secret_value())
    res = E.run(settings=settings, provider=provider, out=tmp_path / "briefing.json")
    print(res["metrics"])
    assert res["metrics"]["pct_sentences_tagged"] == 100.0
    assert res["metrics"]["wrong_numbers"] == 0
    assert res["metrics"]["pct_missing_data_fallback_or_mentioned"] == 100.0
