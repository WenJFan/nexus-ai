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


def test_service_question_without_prior_auth_words_searches_policy(kb):
    from assistant import PriorAuthAssistant as PA
    a = PA(ScriptedLLM(default="Records must show relief after each block [1]."), db_path=kb["db"],
           chroma_dir=kb["chroma"])
    ans = a.ask("Can facet joint injections be repeated in the same week?", state="OH")
    assert ans.route == "policy_search"
    assert a.ask("Do facet joint injections need prior authorization?").route == "service_lookup"


def test_no_answer_is_retried_on_the_top_document_only(kb):
    from assistant import PriorAuthAssistant as PA
    llm = ScriptedLLM(["NO_ANSWER", "Each block must give at least 80% relief [1]."])
    a = PA(llm, db_path=kb["db"], chroma_dir=kb["chroma"])
    ans = a.ask("What records are needed for a medial branch block?", state="OH")
    assert ans.status == "success" and ans.debug.get("retry") == "top_document"
    assert len(llm.calls) == 2
    first, second = (c[1]["content"].split("Sources:", 1)[1] for c in llm.calls)
    assert second.count("\n[") < first.count("\n[")            # fewer sources the second time
    assert ans.citations and ans.citations[0]["index"] == 1


def test_no_answer_twice_is_still_no_answer(kb):
    from assistant import PriorAuthAssistant as PA
    a = PA(ScriptedLLM(default="NO_ANSWER"), db_path=kb["db"], chroma_dir=kb["chroma"])
    assert a.ask("What records are needed for a medial branch block?", state="OH").status == "no_answer"


def test_follow_up_on_a_service_stays_a_lookup(kb, redis_client):
    from assistant import PriorAuthAssistant as PA
    from memory import SessionStore
    a = PA(ScriptedLLM(), store=SessionStore(redis_client), db_path=kb["db"], chroma_dir=kb["chroma"])
    assert a.ask("Do facet joint injections need prior authorization?", "s9").route == "service_lookup"
    follow = a.ask("what about Texas?", "s9")
    assert follow.route == "service_lookup" and "cats" in follow.debug["carried"]


class _BrokenLLM(ScriptedLLM):
    def chat(self, messages):
        self.calls.append(messages)
        raise TimeoutError("ollama timed out")


def test_llm_failure_degrades_to_quoted_passages_and_is_not_cached(kb, redis_client):
    from assistant import PriorAuthAssistant as PA
    from memory import SessionStore
    llm = _BrokenLLM()
    a = PA(llm, store=SessionStore(redis_client), db_path=kb["db"], chroma_dir=kb["chroma"])
    q = "What records are needed for a medial branch block?"
    ans = a.ask(q, "s10", state="OH")
    assert ans.status == "success" and ans.debug.get("llm_error") == "TimeoutError"
    assert ans.answer.startswith("The most relevant passages") and ans.citations
    again = a.ask(q, "s11", state="OH")
    assert not again.cached and len(llm.calls) == 2         # an outage answer is not served from cache
