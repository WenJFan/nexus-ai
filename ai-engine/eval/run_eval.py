"""Evaluate the assistant on eval/questions.jsonl.

Modes
  --llm none     (default) retrieval + routing + lookups only. The LLM is replaced by a stub
                 that cites source [1], so refusal is measured at the retrieval gate.
  --llm ollama   full answers from the local model (OLLAMA_MODEL); also measures how often the
                 model cites valid sources and declines unanswerable questions.

Metrics
  route accuracy               route == expected route
  lookup accuracy              code/service questions: every expected finding matches
                               (program, role, requires_prior_auth, applies_in_state)
  retrieval hit@1, hit@5, MRR  policy questions: a gold document (and page, for guides) is retrieved
  false refusal rate           policy questions answered "no_answer"
  refusal rate                 unanswerable questions answered "no_answer"
  citation rate                success answers on the policy route that carry >= 1 citation
  answer fact recall           policy questions: share of required facts found in the answer text
                               (each fact is a list of regex alternatives written from the gold page)
  facts in retrieved context   policy questions whose retrieved passages contain every required fact:
                               low = retrieval problem; high while correctness is low = generation problem
  answer correctness           policy questions whose answer has every required fact and none of the
                               "must_not" patterns; a refusal counts as wrong. Only meaningful with
                               --llm ollama (the stub does not write answers).
  latency p50 / p95

Splits (--heldout runs the last two as well)
  dev         the 60 questions every change was developed against
  heldout_v1  12 policy questions written after the retrieval focus was chosen; their failures were
              then used to fix routing and program scoping, so they are no longer a clean test
  heldout     12 policy questions written before those fixes and not looked at while making them

Usage (from Nexus-AI/ai-engine):
    python -m eval.run_eval
    python -m eval.run_eval --llm ollama --out eval/results_ollama.json
    python -m eval.run_eval --keyword-only          # BM25 only, no vectors
"""
from __future__ import annotations

import argparse
import json
import re
import statistics
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from assistant import PriorAuthAssistant  # noqa: E402
from coverage_kb.common import CHROMA_DIR, DB_PATH  # noqa: E402
from llm import ScriptedLLM  # noqa: E402


class CiteFirstSource(ScriptedLLM):
    """Stand-in for the LLM: always answers from source [1]."""

    def chat(self, messages):
        self.calls.append(messages)
        return "Answer based on the first source [1]."


def gold_keys(conn, exp: dict, state: str | None) -> set[str]:
    keys = set(exp.get("gold_docs") or [])
    if exp.get("gold_title_like"):
        sql = "SELECT doc_key FROM documents WHERE title LIKE ?"
        params = [f"%{exp['gold_title_like']}%"]
        if state:
            sql += " AND (is_national = 1 OR doc_key IN (SELECT doc_key FROM doc_states WHERE state = ?))"
            params.append(state)
        keys |= {r[0] for r in conn.execute(sql, params)}
    return keys


def score_facts(answer: str, exp: dict) -> dict | None:
    """Required-fact check for one answer. Returns None when the question has no facts."""
    facts = exp.get("facts")
    if not facts:
        return None
    text = answer or ""
    found = [any(re.search(p, text, re.I) for p in alts) for alts in facts]
    bad = [p for p in exp.get("must_not", []) if re.search(p, text, re.I)]
    return {"facts_found": sum(found), "facts_total": len(facts),
            "missing_facts": [alts[0] for alts, ok in zip(facts, found) if not ok],
            "contradictions": bad, "correct": all(found) and not bad}


def context_has_facts(passages: list[str], exp: dict) -> bool | None:
    """Were all required facts present in the retrieved passages the LLM was given?
    Separates retrieval misses (False here) from generation misses (True here, answer wrong)."""
    facts = exp.get("facts")
    if not facts:
        return None
    text = "\n".join(passages or [])
    return all(any(re.search(p, text, re.I) for p in alts) for alts in facts)


def check_findings(expected: list[dict], got: list[dict]) -> bool:
    for e in expected:
        ok = any(g["code"] == e["code"] and g["program"] == e["program"] and g["role"] == e.get("role", "primary")
                 and g["requires_prior_auth"] == e["requires_prior_auth"]
                 and ("applies_in_state" not in e or g["applies_in_state"] == e["applies_in_state"]) for g in got)
        if not ok:
            return False
    return True


class CountingLLM:
    """Counts chat calls so latency can be split into answers that used the LLM and those that did not."""

    def __init__(self, inner):
        self.inner, self.calls = inner, 0

    def chat(self, messages):
        self.calls += 1
        return self.inner.chat(messages)

    def __getattr__(self, name):
        return getattr(self.inner, name)


def pctl(xs: list[float], p: float) -> float | None:
    xs = sorted(xs)
    return round(xs[min(len(xs) - 1, int(p * len(xs)))], 1) if xs else None


def run(args) -> dict:
    if args.llm == "ollama":
        from llm import OllamaLLM
        llm = CountingLLM(OllamaLLM())
        llm.chat([{"role": "user", "content": "Reply with OK."}])   # load the model before timing
        llm.calls = 0
    else:
        llm = CountingLLM(CiteFirstSource())
    assistant = PriorAuthAssistant(llm, store=None, db_path=args.db, chroma_dir=args.chroma_dir,
                                   use_vectors=not args.keyword_only,
                                   min_coverage=args.min_coverage, max_distance=args.max_distance,
                                   focus_docs=args.focus_docs, focus_passages=args.focus_passages)
    conn = assistant._conn()
    questions = [json.loads(line) for line in open(HERE / "questions.jsonl", encoding="utf-8") if line.strip()]
    if args.only:
        questions = [q for q in questions if q["type"] in args.only.split(",")]

    if not args.heldout:
        questions = [q for q in questions if q.get("split", "dev") == "dev"]

    rows = []
    for q in questions:
        calls_before = llm.calls
        t0 = time.time()
        ans = assistant.ask(q["question"], session_id=f"eval-{q['id']}", state=q.get("state"),
                            date_of_service=q.get("date"))
        ms = (time.time() - t0) * 1000
        exp = q["expect"]
        row = {"id": q["id"], "type": q["type"], "split": q.get("split", "dev"), "question": q["question"], "route": ans.route,
               "status": ans.status, "latency_ms": round(ms, 1), "llm_called": llm.calls > calls_before, "answer": ans.answer[:1500],
               "citations": [c["doc_id"] for c in ans.citations]}
        if "route" in exp:
            row["route_ok"] = ans.route == exp["route"]
        if q["type"] == "code":
            row["lookup_ok"] = (not ans.code_findings) if exp.get("no_findings") else \
                check_findings(exp["findings"], ans.code_findings)
        elif q["type"] == "service":
            cats = [f["category"] for f in ans.code_findings]
            row["lookup_ok"] = all(any(c.startswith(e) for c in cats) for e in exp["categories"])
        elif q["type"] == "policy":
            gold = gold_keys(conn, exp, q.get("state"))
            pages = set(exp.get("gold_pages") or [])
            retrieved = ans.debug.get("retrieved", [])
            sections = ans.debug.get("retrieved_sections", [None] * len(retrieved))
            rank = None
            for i, (key, sec) in enumerate(zip(retrieved, sections), 1):
                if key in gold and (not pages or not key.startswith("GUIDE:") or sec in pages):
                    rank = i
                    break
            facts = score_facts(ans.answer if ans.status == "success" else "", exp)
            if facts:
                row.update(facts, context_has_facts=context_has_facts(ans.debug.get("retrieved_text", []), exp))
            row.update(gold=sorted(gold)[:8], retrieved=retrieved, rank=rank,
                       coverage=ans.debug.get("coverage"), best_distance=ans.debug.get("best_distance"))
        else:
            row["refused"] = ans.status == "no_answer"
            row.update(coverage=ans.debug.get("coverage"), best_distance=ans.debug.get("best_distance"))
        rows.append(row)

    def rate(xs):
        xs = list(xs)
        return round(sum(xs) / len(xs), 3) if xs else None

    pol = [r for r in rows if r["type"] == "policy" and r["split"] == "dev"]
    held = [r for r in rows if r["type"] == "policy" and r["split"] == "heldout"]
    held_v1 = [r for r in rows if r["type"] == "policy" and r["split"] == "heldout_v1"]
    dev_rows = [r for r in rows if r["split"] == "dev"]
    lat = sorted(r["latency_ms"] for r in dev_rows)

    def answer_metrics(rs):
        return {"n": len(rs),
                "retrieval_hit@5": rate(r["rank"] is not None and r["rank"] <= 5 for r in rs),
                "facts_in_retrieved_context": rate(r["context_has_facts"] for r in rs if "context_has_facts" in r),
                "answer_fact_recall": round(sum(r.get("facts_found", 0) for r in rs) /
                                            max(1, sum(r.get("facts_total", 0) for r in rs)), 3),
                "answer_correct_rate": rate(r["correct"] for r in rs if "correct" in r)}
    summary = {
        "n_questions": len(dev_rows),
        "mode": f"llm={args.llm}, vectors={'off' if args.keyword_only else assistant.meta.get('embedder')}, "
                f"focus={args.focus_docs}x{args.focus_passages}",
        "route_accuracy": rate(r["route_ok"] for r in dev_rows if "route_ok" in r),
        "lookup_accuracy": rate(r["lookup_ok"] for r in dev_rows if "lookup_ok" in r),
        "retrieval_hit@1": rate(r["rank"] == 1 for r in pol),
        "retrieval_hit@5": rate(r["rank"] is not None and r["rank"] <= 5 for r in pol),
        "retrieval_mrr": rate((1 / r["rank"]) if r["rank"] else 0 for r in pol),
        "false_refusal_rate": rate(r["status"] == "no_answer" for r in pol),
        "refusal_rate_unanswerable": rate(r["refused"] for r in rows if r["type"] == "unanswerable"),
        "citation_rate": rate(bool(r["citations"]) for r in pol if r["status"] == "success"),
        **{k: v for k, v in answer_metrics(pol).items() if k in
           ("answer_fact_recall", "answer_correct_rate", "facts_in_retrieved_context")},
        "latency_ms_p50": round(statistics.median(lat), 1) if lat else None,
        "latency_ms_p95": round(lat[min(len(lat) - 1, int(0.95 * len(lat)))], 1) if lat else None,
        "latency_ms_by_route": {
            route: {"n": len(xs), "p50": pctl(xs, 0.5), "p95": pctl(xs, 0.95)}
            for route in ("code_lookup", "service_lookup", "policy_search")
            if (xs := [r["latency_ms"] for r in rows if r["route"] == route])},
        "llm_answer_latency_ms": {
            "n": len(llm_lat := [r["latency_ms"] for r in rows if r["llm_called"]]),
            "p50": pctl(llm_lat, 0.5), "p95": pctl(llm_lat, 0.95)},
        "data_as_of": assistant.data_as_of,
        "heldout_v1_policy": answer_metrics(held_v1) if held_v1 else None,
        "heldout_policy": answer_metrics(held) if held else None,
    }
    return {"summary": summary, "rows": rows}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--llm", choices=["none", "ollama"], default="none")
    ap.add_argument("--keyword-only", action="store_true")
    ap.add_argument("--only", help="comma list of types: code,service,policy,unanswerable")
    ap.add_argument("--min-coverage", type=float, default=0.6)
    ap.add_argument("--max-distance", type=float, default=0.6)
    ap.add_argument("--db", type=Path, default=DB_PATH)
    ap.add_argument("--chroma-dir", type=Path, default=CHROMA_DIR)
    ap.add_argument("--out", type=Path, default=HERE / "results.json")
    ap.add_argument("--show-failures", action="store_true")
    ap.add_argument("--focus-docs", type=int, default=2, help="second-pass documents (0 = off)")
    ap.add_argument("--focus-passages", type=int, default=5)
    ap.add_argument("--heldout", action="store_true",
                    help="also run the held-out policy questions (report them, do not tune on them)")
    args = ap.parse_args(argv)
    res = run(args)
    args.out.write_text(json.dumps(res, indent=2), encoding="utf-8")
    for k, v in res["summary"].items():
        print(f"{k:28s} {v}")
    if args.show_failures:
        for r in res["rows"]:
            bad = (r.get("route_ok") is False or r.get("lookup_ok") is False or
                   (r["type"] == "policy" and (r.get("rank") is None or r["status"] != "success"
                                               or r.get("correct") is False)) or
                   (r["type"] == "unanswerable" and not r["refused"]))
            if bad:
                print(f"\nFAIL {r['id']} [{r['type']}] {r['question']}\n  route={r['route']} status={r['status']} "
                      f"rank={r.get('rank')} cov={r.get('coverage')} dist={r.get('best_distance')} "
                      f"missing={r.get('missing_facts')} in_context={r.get('context_has_facts')} "
                      f"contradicts={r.get('contradictions')}\n"
                      f"  retrieved={r.get('retrieved')}\n  gold={r.get('gold')}\n  answer={r['answer'][:200]!r}")
    print(f"\nwrote {args.out}")


if __name__ == "__main__":
    main()
