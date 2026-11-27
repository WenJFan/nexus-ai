"""Routing fixes found by the held-out eval questions: category matching on context words,
eligibility questions without the word "criteria", and one program's guide per question."""
from __future__ import annotations

import pytest

from assistant import PriorAuthAssistant
from entities import extract
from llm import ScriptedLLM


@pytest.mark.parametrize("q,req", [
    ("How old must a patient be for hypoglossal nerve stimulation?", True),
    ("What hearing test result qualifies a patient for a cochlear implant?", True),
    ("What pain score is required before vertebral augmentation?", True),
    ("Does Botox need prior authorization?", False),
    ("Is kyphoplasty subject to prior authorization in Texas?", False),
])
def test_eligibility_questions_ask_requirements(q, req):
    assert extract(q).asks_requirements is req


def _with_categories(kb, cats):
    a = PriorAuthAssistant(ScriptedLLM(), db_path=kb["db"], chroma_dir=kb["chroma"])
    a.categories = [{"program": p, "category": name, "codes": [], "policy_refs": "", "start": "", "words": set(w)}
                    for p, name, w in cats]
    return a


def test_context_words_alone_do_not_match_a_category(kb):
    a = _with_categories(kb, [
        ("OPD", "Implanted Spinal Neurostimulators", {"implanted", "neurostimulator", "spinal"}),
        ("WISER", "Hypoglossal Nerve Stimulation for Obstructive Sleep Apnea",
         {"hypoglossal", "apnea", "obstructive", "sleep"}),
        ("WISER", "Incontinence Control Devices", {"incontinence", "device"}),
    ])
    names = lambda q: [c["category"] for c in a.match_categories(q)]   # noqa: E731
    assert names("What hearing test result qualifies a patient for a cochlear implant?") == []
    assert names("When is CPAP covered for obstructive sleep apnea?") == []
    assert names("Does hypoglossal nerve stimulation need prior auth?") == [
        "Hypoglossal Nerve Stimulation for Obstructive Sleep Apnea"]
    assert names("Do implanted spinal neurostimulators need prior auth?") == ["Implanted Spinal Neurostimulators"]
    # a category made only of context words still matches on its own words
    assert names("Do incontinence control devices need prior auth?") == ["Incontinence Control Devices"]


@pytest.mark.parametrize("q,excluded", [
    ("How fast are expedited WISeR requests completed?", ["GUIDE:OPD"]),
    ("How long does the MAC have to decide an initial OPD request?", ["GUIDE:WISER"]),
    ("Is a hospital outpatient department exempt?", ["GUIDE:WISER"]),
    ("How do OPD and WISeR timelines differ?", []),
    ("What are the criteria for cervical fusion?", []),
])
def test_question_naming_one_program_excludes_the_other_guide(q, excluded):
    assert PriorAuthAssistant._other_guides(q) == excluded


def test_search_can_exclude_documents(kb):
    a = PriorAuthAssistant(ScriptedLLM(), db_path=kb["db"], chroma_dir=kb["chroma"])
    kb_search = a._kb()
    q = "prior authorization request decision letter"
    assert any(h["doc_key"] == "GUIDE:OPD" for h in kb_search.search(q, k=10))
    assert all(h["doc_key"] != "GUIDE:OPD" for h in kb_search.search(q, k=10, exclude_docs=["GUIDE:OPD"]))
