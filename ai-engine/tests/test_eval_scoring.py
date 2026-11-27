"""Answer-level scoring used by eval/run_eval.py."""
from eval.run_eval import context_has_facts, score_facts

EXP = {"facts": [[r"\b(2|two) calendar days"], ["Medicare Advantage"]], "must_not": [r"business days"]}


def test_all_facts_present_is_correct():
    s = score_facts("Expedited requests take 2 calendar days; Medicare Advantage is excluded.", EXP)
    assert s["correct"] and s["facts_found"] == 2 and s["missing_facts"] == []


def test_missing_fact_and_alternatives():
    s = score_facts("Expedited requests take two calendar days.", EXP)
    assert not s["correct"] and s["facts_found"] == 1 and s["missing_facts"] == ["Medicare Advantage"]


def test_must_not_marks_contradiction():
    s = score_facts("2 calendar days, or 2 business days; Medicare Advantage too.", EXP)
    assert s["facts_found"] == 2 and s["contradictions"] and not s["correct"]


def test_refusal_scores_zero_and_no_facts_returns_none():
    assert score_facts("", EXP)["facts_found"] == 0
    assert score_facts("anything", {}) is None


def test_context_check():
    assert context_has_facts(["... within 2 calendar days ...", "Medicare Advantage plans"], EXP) is True
    assert context_has_facts(["within 2 calendar days"], EXP) is False
    assert context_has_facts(["x"], {}) is None
