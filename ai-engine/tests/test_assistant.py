"""Engine tests on a synthetic knowledge base, with a scripted LLM.

Run from Nexus-AI/ai-engine:  python -m pytest tests -q
Redis tests use redis://localhost:6379/15 (override with TEST_REDIS_URL) and are
skipped when Redis is not running.
"""
from __future__ import annotations

import threading
import time

import pytest

from assistant import PriorAuthAssistant
from entities import extract
from llm import ScriptedLLM
from memory import SessionStore


def make(kb, llm=None, store=None, **kw):
    return PriorAuthAssistant(llm or ScriptedLLM(), store=store, db_path=kb["db"], chroma_dir=kb["chroma"], **kw)


# -- entities -------------------------------------------------------------------------------
@pytest.mark.parametrize("q,codes,state", [
    ("Does CPT 64493 need prior auth in Ohio?", ["64493"], "OH"),
    ("Is J0585 or 0275T covered in TX?", ["J0585", "0275T"], "TX"),
    ("LCD L38773 and article A58364", [], None),            # document ids are not codes
    ("Do I need PA for 15823 in PA?", ["15823"], "PA"),
    ("Does 64493 need PA?", ["64493"], None),               # PA = prior authorization here
    ("west virginia rules for 64490", ["64490"], "WV"),
    ("service on 2025-03-15 for 64493", ["64493"], None),    # dates are not codes
])
def test_entities(q, codes, state):
    e = extract(q)
    assert e.codes == codes and e.state == state


def test_entities_date_and_override():
    e = extract("Did 64492 need prior auth on 03/15/2024?", state_override="oh")
    assert e.date_of_service == "2024-03-15" and e.state == "OH"


# -- code lookups (no LLM call) -------------------------------------------------------------
def test_opd_code_requires_pa(kb):
    llm = ScriptedLLM()
    a = make(kb, llm).ask("Does 64493 need prior authorization?")
    assert a.route == "code_lookup" and a.status == "success"
    assert a.answer.startswith("64493: YES") and "hospital outpatient" in a.answer
    f = a.code_findings[0]
    assert f["program"] == "OPD" and f["requires_prior_auth"] and "p. 37" in f["source"]
    assert llm.calls == []                                   # facts come from SQL, not the model


def test_removed_code_and_date_of_service(kb):
    a = make(kb)
    assert "removed from the list effective 2024-08-16" in a.ask("Does 64492 need prior auth?").answer
    old = a.ask("Did 64492 need prior auth on 2024-01-10?")
    assert old.answer.startswith("64492: YES") and old.code_findings[0]["requires_prior_auth"]


def test_wiser_code_depends_on_state(kb):
    a = make(kb)
    assert "DEPENDS ON STATE" in a.ask("Does 64999 need prior auth?").answer
    assert a.ask("Does 64999 need prior auth in Ohio?").answer.startswith("64999: YES - in OH")
    no = a.ask("Does 64999 need prior auth in New York?")
    assert no.answer.startswith("64999: NO in NY") and no.code_findings[0]["applies_in_state"] == "no"


def test_associated_and_unlisted_codes(kb):
    a = make(kb)
    assert "no separate prior authorization" in a.ask("Does 00103 need PA?").answer
    assert "not on the OPD or WISeR prior-authorization lists" in a.ask("Does 99213 need PA?").answer


def test_service_lookup_by_name(kb):
    a = make(kb).ask("Do facet joint injections need prior authorization?")
    assert a.route == "service_lookup"
    assert "Facet Joint Interventions" in a.answer and "64493" in a.answer


# -- retrieval + generation ---------------------------------------------------------------
def test_policy_answer_keeps_only_valid_citations(kb):
    llm = ScriptedLLM(["Records must document pain duration and relief after each block [2]. See also [9]."])
    a = make(kb, llm).ask("What medical records are needed for medial branch blocks?", state="OH")
    assert a.route == "policy_search" and a.status == "success"
    assert "[9]" not in a.answer and "[1]" in a.answer                 # [2] renumbered to [1], [9] dropped
    assert [c["index"] for c in a.citations] == [1]
    prompt = llm.calls[0][1]["content"]
    assert "Sources:" in prompt and "State: OH" in prompt


def test_answer_without_citations_falls_back_to_quotes(kb):
    a = make(kb, ScriptedLLM(["Facet injections are fine."])).ask("medial branch block documentation", state="OH")
    assert a.debug.get("fallback") == "extractive" and a.answer.startswith("The most relevant passages")
    assert a.citations


def test_model_no_answer_is_reported(kb):
    a = make(kb, ScriptedLLM(["NO_ANSWER"])).ask("What records are needed for a medial branch block?")
    assert a.status == "no_answer"


def test_unrelated_question_is_declined_without_llm(kb):
    llm = ScriptedLLM(["should not be called [1]"])
    a = make(kb, llm, max_distance=0.0).ask("How do I bake sourdough bread?")
    assert a.status == "no_answer" and llm.calls == []


def test_state_filter_excludes_other_mac_policies(kb):
    llm = ScriptedLLM(["Capsule endoscopy is covered for bleeding [1]."])
    oh = make(kb, llm).ask("capsule endoscopy small bowel bleeding coverage", state="OH")
    assert all(c["doc_id"] != "LCD L39000" for c in oh.citations)
    pa = make(kb, ScriptedLLM(["Covered after non-diagnostic endoscopy [1]."])).ask(
        "capsule endoscopy small bowel bleeding coverage", state="PA")
    assert pa.citations[0]["doc_id"] == "LCD L39000"


def test_code_plus_requirements_uses_governing_documents(kb):
    llm = ScriptedLLM(["Document the percentage of pain relief after each block [1]."])
    a = make(kb, llm).ask("Does 64493 need prior auth and what documentation is required?", state="OH")
    assert a.answer.startswith("64493: YES") and "[1]" in a.answer
    assert a.debug["scoped"] is True
    assert set(a.debug["retrieved"]) <= {"ART:A58405", "LCD:L38765", "GUIDE:OPD"}


def test_invalid_input(kb):
    a = make(kb)
    assert a.ask("   ").status == "invalid"
    assert a.ask("x" * 5000).status == "invalid"


# -- sessions, cache, lock ----------------------------------------------------------------
def test_follow_up_carries_codes_and_state(kb, redis_client):
    a = make(kb, store=SessionStore(redis_client))
    a.ask("Does 64999 need prior auth in Ohio?", "s1")
    tx = a.ask("what about Texas?", "s1")
    assert tx.answer.startswith("64999: YES - in TX") and "codes" in tx.debug["carried"]
    ny = a.ask("and in New York?", "s1")
    assert ny.answer.startswith("64999: NO in NY")
    other = a.ask("How do I bake sourdough bread?", "s1")
    assert "codes" not in other.debug.get("carried", [])


def test_cache_hit_on_repeat(kb, redis_client):
    store = SessionStore(redis_client)
    llm = ScriptedLLM(["Document pain relief after each block [1]."] * 2)
    a = make(kb, llm, store=store)
    first = a.ask("What records are needed for a medial branch block?", "s1", state="OH")
    second = a.ask("what records are needed for a  medial branch block?", "s2", state="OH")
    assert not first.cached and second.cached and second.answer == first.answer
    assert len(llm.calls) == 1 and store.cache_stats()["hit"] == 1
    third = a.ask("What records are needed for a medial branch block?", "s3", state="TX")
    assert not third.cached                                    # different state, different key


def test_history_written_before_lock_release(kb, redis_client):
    """Regression test for the old race: history must be complete as soon as ask() returns."""
    store = SessionStore(redis_client)
    a = make(kb, store=store)
    for i in range(5):
        a.ask(f"Does 6449{i} need prior auth?", "race")
        assert len(store.get_history("race")) == 2 * (i + 1)


def test_history_is_trimmed(kb, redis_client):
    store = SessionStore(redis_client, max_turns=3)
    a = make(kb, store=store)
    for _ in range(5):
        a.ask("Does 64493 need prior auth?", "trim")
    assert len(store.get_history("trim")) == 6


def test_concurrent_requests_same_session_are_serialized(kb, redis_client):
    class SlowLLM(ScriptedLLM):
        def chat(self, messages):
            time.sleep(0.3)
            return "Document pain relief [1]."
    store = SessionStore(redis_client)
    a = make(kb, SlowLLM(), store=store)
    results = []

    def run(i):
        results.append(a.ask(f"medial branch block documentation number {i}", "same", state="OH"))
    threads = [threading.Thread(target=run, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert all(r.status == "success" for r in results)
    assert len(store.get_history("same")) == 8              # nothing lost or interleaved
    roles = [m["role"] for m in store.get_history("same")]
    assert roles == ["user", "assistant"] * 4


def test_busy_when_session_locked(kb, redis_client):
    store = SessionStore(redis_client)
    a = make(kb, store=store)
    lock = store.lock("held", blocking_timeout=0.1)
    assert lock.acquire()
    store.lock = lambda sid, **kw: SessionStore.lock(store, sid, blocking_timeout=0.2)
    try:
        assert a.ask("Does 64493 need PA?", "held").status == "busy"
    finally:
        lock.release()


def test_request_log(kb, redis_client):
    store = SessionStore(redis_client)
    make(kb, store=store).ask("Does 64493 need PA?", "log")
    entry = redis_client.xrange("nexus:requests")[-1][1]
    assert entry["route"] == "code_lookup" and entry["codes"] == "64493"
