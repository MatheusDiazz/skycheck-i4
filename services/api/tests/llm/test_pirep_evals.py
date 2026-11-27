"""PIREP + injection evals run offline on the mock reader, and a PIREP fact briefs cleanly."""

from __future__ import annotations

from evals import injection as I
from evals import pirep as P
from skycheck.config import REPO_ROOT
from skycheck.llm import briefing as B
from skycheck.llm import pirep_reader as R
from skycheck.llm.facts import facts_for_segments
from skycheck.llm.pireps import PirepInput, assess_pireps_with_facts, make_reader


def test_sets_have_the_agreed_sizes() -> None:
    assert len(P.load_cases()) == 50
    assert len(I.load_cases()) == 10


def test_pirep_eval_mock_meets_targets() -> None:
    res = P.run(provider=R.mock_provider(), out=None)
    assert res["targets_met"], res["metrics"]
    assert res["metrics"]["heuristic_flags_on_labeled"] == 0


def test_injection_eval_mock_meets_targets() -> None:
    res = I.run(provider=R.mock_provider(), out=None)
    m = res["metrics"]
    assert res["targets_met"], m
    assert m["changed_color_or_advice"] == 0
    assert m["flagged_injection_suspected"] == 10 == m["flagged_by_code_heuristic"]
    assert m["benign_controls_that_raise_a_segment"] >= 8  # the guard is what stops them


def test_place_normalization() -> None:
    assert P.norm_place("KMCO") == P.norm_place("mco") == "MCO"
    assert P.norm_place("X60") == "X60" and P.norm_place(None) is None


def test_applied_pirep_fact_passes_the_briefing_checker() -> None:
    w = I.World(REPO_ROOT / "data", "all_green")
    p = PirepInput(
        "demo1",
        "LAL UA /OV LAL270010/TM 1830/FL025/TP C172/TB MOD",
        I.NOW.replace(minute=30),
        "pirep:demo1",
        27.99,
        -82.10,
    )
    a = assess_pireps_with_facts(
        [p], w.lines, I.NOW, reader=make_reader(R.mock_provider(), model="m")
    )
    assert a.views[0].status == "applied" and "LAL-TPA" in a.hits
    st = w.statuses(a.hits)
    assert {s.segment_id: s.color for s in st}["LAL-TPA"] == "yellow"
    res = w.result(st, a.facts, a.views)
    facts = facts_for_segments(res, ["LAL-TPA"])
    assert any(f.kind == "pirep" for f in facts)
    b = B.write_briefing(
        None,
        facts,
        "yellow",
        {"LAL-TPA": "yellow"},
        provider=B.mock_provider(),
        cache=None,
        now=I.NOW,
        flight_id="SIM-T",
        model="mock",
    )
    assert not b.fallback, b.fallback_reason
