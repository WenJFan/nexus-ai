"""Medicare prior-authorization & coverage assistant.

Request flow
  1. Entities (rules): CPT/HCPCS codes, state, date of service, intent.
  2. Route:
       code_lookup     codes in the question  -> SQL over the CMS prior-auth lists (exact answer)
       service_lookup  a service name + "prior auth?" -> same, by service category
       policy_search   everything else        -> hybrid retrieval over NCD/LCD/Articles/guides
     Code and service routes also retrieve policy text when the question asks
     about requirements (documentation, criteria, ...), restricted to the
     documents that govern those codes.
  3. Answer: lookups are rendered from data (no LLM). Policy text is
     summarised by the LLM from numbered sources; every answer must cite
     sources, out-of-range citations are dropped, and an answer without any
     valid citation falls back to quoting the passages. If retrieval is weak
     the assistant declines instead of guessing.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from coverage_kb.common import CHROMA_DIR, DB_PATH, connect
from coverage_kb.pa_codes import lookup as pa_lookup
from coverage_kb.search import CoverageSearch, open_vector_index, query_terms
from entities import ABBREVS, STATES, Entities, extract, today

log = logging.getLogger("nexus.assistant")

PROMPT_VERSION = "pa-v3"
MAX_QUESTION_CHARS = 2000
WISER_STATES = ["AZ", "NJ", "OH", "OK", "TX", "WA"]
TYPE_LABEL = {"LCD": "LCD", "ARTICLE": "Article", "NCD": "NCD", "GUIDE": "Guide"}

SYSTEM_PROMPT = """You are Nexus, an assistant for Medicare Fee-for-Service (Original Medicare) prior authorization and coverage rules.
Rules:
- Use ONLY the numbered sources below. Do not use outside knowledge.
- Put source numbers after every factual sentence, like [1] or [2][3].
- Give the exact numbers the sources state (days, percentages, scores, counts, ages, time windows).
- If any source answers the question, answer from it even when the other sources are unrelated.
  Reply with exactly NO_ANSWER only if no source contains the answer.
- Local policies (LCDs and Articles) apply only in the states of their contractor; name the policy you rely on.
- Be concise: at most 6 sentences or bullet points. Do not give medical or legal advice."""

_FOLLOWUP_RE = re.compile(r"(?i)^\s*(what|how)\s+about\b|^\s*(and|also|same)\b|^\s*(in|for)\s+[A-Za-z]")
_STATE_WORDS = {w for name in STATES for w in name.split()} | {a.lower() for a in ABBREVS}
# Common names that do not appear in CMS category titles.
ALIASES = {"botox": "botulinum", "eyelid": "blepharoplasty", "nose": "rhinoplasty", "varicose": "vein",
           "erectile": "impotence", "kyphoplasty": "vertebral", "vertebroplasty": "vertebral",
           "inspire": "hypoglossal", "esi": "epidural", "rfa": "facet", "scs": "neurostimulators"}
GENERIC = {"and", "related", "services", "service", "the", "for", "with", "treatment", "application", "including",
           "injection", "injections", "nerve", "stimulation", "stimulator", "stimulators", "lower", "chronic", "non",
           "healing", "management", "pain", "excision", "tissue", "repair", "removal", "induced", "devices",
           "control", "diagnosis", "disc", "excess", "skin", "subcutaneous", "extremity", "extremities", "wound",
           "wounds", "lcd", "ncd", "percutaneous", "fracture", "compression", "for"}

# Words in category titles that describe a body site, device type or condition rather than the
# procedure itself. A question must share at least one other word with a category to match it:
# "cochlear implant" is not "Implanted Spinal Neurostimulators", "CPAP for obstructive sleep apnea"
# is not "Hypoglossal Nerve Stimulation for ... Obstructive Sleep Apnea".
CONTEXT_WORDS = {"implanted", "spinal", "joint", "intervention", "device", "diagnosi", "obstructive", "sleep",
                 "apnea", "urinary", "incontinence", "knee", "cervical", "ablation", "percutaneou", "exces",
                 "subcutaneou", "extremitie", "lesion", "tract"}
# Which operational guide a question is about, when it names one.
_PROGRAM_RE = {"OPD": re.compile(r"(?i)\bOPD\b|hospital outpatient"),
               "WISER": re.compile(r"(?i)\bWISeR\b")}


@dataclass
class Answer:
    answer: str
    status: str                      # success | no_answer | busy | error | invalid
    route: str = ""
    citations: list[dict] = field(default_factory=list)
    code_findings: list[dict] = field(default_factory=list)
    state: str = ""
    cached: bool = False
    latency_ms: int = 0
    data_as_of: str = ""
    debug: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)


def _stem(w: str) -> str:
    w = w.lower()
    return w[:-1] if len(w) > 4 and w.endswith("s") else w


def _word_match(a: str, b: str) -> bool:
    if len(a) >= 6 and len(b) >= 6:
        return a[:6] == b[:6]
    return a == b


class PriorAuthAssistant:
    def __init__(self, llm, store=None, db_path: Path = DB_PATH, chroma_dir: Path = CHROMA_DIR,
                 use_vectors: bool = True, k: int = 5, min_coverage: float = 0.6, max_distance: float = 0.6,
                 focus_docs: int = 2, focus_passages: int = 5):
        self.llm, self.store = llm, store
        self.db_path, self.k = Path(db_path), k
        # Second retrieval pass inside the top documents (see CoverageSearch.focus); 0 turns it off.
        self.focus_docs, self.focus_passages = focus_docs, focus_passages
        self.min_coverage, self.max_distance = min_coverage, max_distance
        self._local = threading.local()
        conn = self._conn()
        self.meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
        self.data_as_of = self.meta.get("mcd_lcd_data_as_of", "")
        self.version = "|".join([self.data_as_of, self.meta.get("indexed_at", ""), self.meta.get("embedder", ""),
                                 PROMPT_VERSION, getattr(llm, "name", ""), f"focus{focus_docs}x{focus_passages}"])
        self.collection = self.embedder = None
        if use_vectors and self.meta.get("embedder"):
            self.collection, self.embedder = open_vector_index(Path(chroma_dir), self.meta)
        self.guides = {r["doc_id"]: dict(r) for r in conn.execute(
            "SELECT doc_id, title, url, effective_date FROM documents WHERE doc_type='GUIDE'")}
        self._load_categories(conn)

    # -- per-thread resources (gRPC serves requests from a thread pool) -------------------
    def _conn(self):
        if not hasattr(self._local, "conn"):
            self._local.conn = connect(self.db_path, readonly=True)
        return self._local.conn

    def _kb(self) -> CoverageSearch:
        if not hasattr(self._local, "kb"):
            self._local.kb = CoverageSearch(conn=self._conn(), collection=self.collection, embedder=self.embedder,
                                            use_vectors=False)
        return self._local.kb

    def _load_categories(self, conn) -> None:
        rows = conn.execute("""SELECT c.program_id, c.service_category, c.code, c.policy_refs,
                                      sc.effective_start
                               FROM pa_codes c LEFT JOIN pa_service_categories sc
                                 ON sc.program_id = c.program_id AND sc.category = c.service_category
                               WHERE c.code_role = 'primary' AND c.service_category <> ''
                                 AND (c.effective_end = '' OR c.effective_end > ?)""", (today(),)).fetchall()
        cats: dict[tuple, dict] = {}
        for r in rows:
            key = (r["program_id"], r["service_category"])
            c = cats.setdefault(key, {"program": r["program_id"], "category": r["service_category"], "codes": [],
                                      "policy_refs": r["policy_refs"], "start": r["effective_start"] or ""})
            c["codes"].append(r["code"])
        df: dict[str, int] = {}
        for c in cats.values():
            words = {_stem(w) for w in re.findall(r"[A-Za-z]+", re.sub(r"\(.*?\)", "", c["category"]))}
            c["words"] = {w for w in words if len(w) >= 4 and w not in GENERIC}
            for w in c["words"]:
                df[w] = df.get(w, 0) + 1
        for c in cats.values():   # words shared by many categories do not identify a service
            c["words"] = {w for w in c["words"] if df[w] <= 2}
        self.categories = list(cats.values())

    # -- entity helpers ---------------------------------------------------------------------
    def match_categories(self, question: str) -> list[dict]:
        words = [_stem(ALIASES.get(w.lower(), w)) for w in re.findall(r"[A-Za-z]+", question)]
        words = [w for w in words if len(w) >= 3 and w not in _STATE_WORDS]
        scored = []
        for c in self.categories:
            matched = {w for w in c["words"] if any(_word_match(q, w) for q in words)}
            anchors = (c["words"] - CONTEXT_WORDS) or c["words"]
            if matched & anchors:
                scored.append((len(matched), c))
        if not scored:
            return []
        best = max(s for s, _ in scored)
        return [c for s, c in scored if s == best]

    # -- main entry point -------------------------------------------------------------------
    def ask(self, question: str, session_id: str = "default", state: str | None = None,
            date_of_service: str | None = None) -> Answer:
        t0 = time.time()
        question = (question or "").strip()
        if not question:
            return Answer("Please ask a question.", "invalid")
        if len(question) > MAX_QUESTION_CHARS:
            return Answer(f"Questions are limited to {MAX_QUESTION_CHARS} characters.", "invalid")

        lock = self.store.lock(session_id) if self.store else None
        if lock is not None and not lock.acquire():
            return Answer("Still working on your previous question in this session; try again in a moment.", "busy")
        try:
            ctx = self.store.get_context(session_id) if self.store else {}
            ents = extract(question, state, date_of_service)
            carried = self._carry_over(question, ents, ctx)
            cats = [] if ents.codes else self.match_categories(question)
            if not ents.codes and not cats and ctx.get("cats") and "cats" in carried:
                cats = [c for c in self.categories if f"{c['program']}|{c['category']}" in ctx["cats"]]

            key = None
            if self.store:
                key = self.store.cache_key(self.version, q=" ".join(question.lower().split()), state=ents.state,
                                           date=ents.date_of_service, codes=ents.codes,
                                           cats=[c["category"] for c in cats])
                hit = self.store.cache_get(key)
                if hit:
                    ans = Answer(**{**hit, "cached": True})
                    self._finish(session_id, question, ans, ents, cats, t0, write_cache=None)
                    return ans

            if ents.codes:
                ans = self._answer_codes(question, ents)
            # A service named in a prior-auth question gets the lookup; any other question about it
            # ("can more than one region be injected?") needs the coverage text. A short follow-up
            # that only carries the previous service over ("what about Ohio?") stays a lookup.
            elif cats and (ents.asks_prior_auth or ("cats" in carried and not ents.asks_requirements)):
                ans = self._answer_service(question, ents, cats)
            else:
                ans = self._answer_policy(question, ents, cats)
            ans.debug["carried"] = carried
            self._finish(session_id, question, ans, ents, cats, t0, write_cache=key)
            return ans
        except Exception as e:  # never leak a stack trace to the client
            log.exception("request failed")
            return Answer(f"Internal error: {type(e).__name__}", "error", latency_ms=int((time.time() - t0) * 1000))
        finally:
            if lock is not None:
                self.store.release(lock)

    def _carry_over(self, question: str, ents: Entities, ctx: dict) -> list[str]:
        carried = []
        if not ents.state and ctx.get("state"):
            ents.state = ctx["state"]
            carried.append("state")
        # A follow-up ("what about Texas?", "is it covered?") is short, names no new code or service,
        # and either reads like a follow-up or only adds a state / asks about prior auth or requirements.
        followup = (len(question.split()) <= 10 and not self.match_categories(question) and
                    (bool(_FOLLOWUP_RE.search(question)) or ents.state_from_question or ents.asks_prior_auth
                     or ents.asks_requirements))
        if not ents.codes and ctx.get("codes") and followup:
            ents.codes = list(ctx["codes"])
            ents.asks_prior_auth = True
            carried.append("codes")
        elif not ents.codes and ctx.get("cats") and followup:
            carried.append("cats")
        return carried

    def _finish(self, session_id, question, ans: Answer, ents: Entities, cats, t0, write_cache):
        ans.latency_ms = int((time.time() - t0) * 1000)
        ans.state = ents.state or ""
        ans.data_as_of = self.data_as_of
        if not self.store:
            return
        if write_cache and ans.status in ("success", "no_answer") and "llm_error" not in ans.debug:
            self.store.cache_put(write_cache, {k: v for k, v in ans.to_dict().items()
                                               if k not in ("cached", "latency_ms", "debug")})
        self.store.append_turn(session_id, question, ans.answer)
        self.store.set_context(session_id, state=ents.state, codes=ents.codes,
                               cats=[f"{c['program']}|{c['category']}" for c in cats])
        self.store.log_request(session=session_id, route=ans.route, status=ans.status, cached=int(ans.cached),
                               latency_ms=ans.latency_ms, state=ans.state, codes=",".join(ents.codes))

    # -- routes -----------------------------------------------------------------------------
    def _answer_codes(self, question: str, ents: Entities) -> Answer:
        conn = self._conn()
        on = ents.date_of_service or today()
        findings, lines, related = [], [], set()
        for code in ents.codes:
            hits = pa_lookup(conn, code, ents.state, on)
            fs = [self._finding(h, code, ents.state, on) for h in hits]
            # WISeR repeats primary codes in its associated list; the primary entry is the answer.
            primary_programs = {f["program"] for f in fs if f["role"] == "primary"}
            fs = [f for f in fs if f["role"] == "primary" or f["program"] not in primary_programs]
            findings += fs
            lines.append(self._code_sentence(code, fs, ents.state, on))
            related |= self._related_docs(code, fs)
        answer = "\n".join(lines)
        ans = Answer(answer, "success", route="code_lookup", code_findings=findings)
        if ents.asks_requirements:
            self._append_policy(ans, question, ents, sorted(related))
        return ans

    def _answer_service(self, question: str, ents: Entities, cats: list[dict]) -> Answer:
        on = ents.date_of_service or today()
        lines, findings, related = [], [], set()
        for c in cats:
            lines.append(self._category_sentence(c, ents.state, on))
            findings.append({"code": "", "program": c["program"], "role": "primary", "category": c["category"],
                             "policy_refs": c["policy_refs"], "requires_prior_auth": self._category_applies(c, ents.state) is not False,
                             "applies_in_state": self._tri(self._category_applies(c, ents.state)),
                             "in_effect": not c["start"] or c["start"] <= on,
                             "source": self._guide_label(c["program"])})
            for code in c["codes"]:
                related |= self._related_docs(code, [{"program": c["program"], "policy_refs": c["policy_refs"]}])
        ans = Answer("\n".join(lines), "success", route="service_lookup", code_findings=findings)
        if ents.asks_requirements:
            self._append_policy(ans, question, ents, sorted(related))
        return ans

    def _answer_policy(self, question: str, ents: Entities, cats: list[dict]) -> Answer:
        ans = Answer("", "success", route="policy_search")
        self._append_policy(ans, question, ents, None)
        if cats and ans.status == "success":
            notes = [self._category_sentence(c, ents.state, ents.date_of_service or today()) for c in cats]
            ans.answer += "\n\nRelated prior-authorization rule:\n" + "\n".join(notes)
        return ans

    # -- retrieval + generation ---------------------------------------------------------------
    def _append_policy(self, ans: Answer, question: str, ents: Entities, doc_keys: list[str] | None) -> None:
        kb = self._kb()
        hits = kb.search(question, k=self.k, state=ents.state, doc_keys=doc_keys) if doc_keys else []
        scoped = bool(hits)
        if not hits:
            hits = kb.search(question, k=self.k, state=ents.state, exclude_docs=self._other_guides(question))
        coverage, best = self._confidence(question, hits)
        ans.debug.update(retrieved=[h["doc_key"] for h in hits], retrieved_sections=[h["section"] for h in hits],
                         coverage=round(coverage, 2),
                         best_distance=best, scoped=scoped)
        lookup_answered = bool(ans.answer)
        weak = not hits or (not scoped and coverage < self.min_coverage
                            and (best is None or best > self.max_distance))
        if weak:
            if lookup_answered:
                ans.answer += "\n\nI could not find policy text in the loaded CMS documents that answers the rest of the question."
            else:
                ans.status = "no_answer"
                ans.answer = (f"I could not find a Medicare coverage policy in the loaded CMS documents "
                              f"(data as of {self.data_as_of}) that answers this. Try naming the service, "
                              f"CPT/HCPCS code, or state, or search the Medicare Coverage Database.")
            return

        if self.focus_docs:
            hits = kb.focus(question, hits, self.k, state=ents.state,
                            top_docs=self.focus_docs, per_doc=self.focus_passages)
        ans.debug["retrieved_text"] = [h["text"] for h in hits]     # what the LLM is given
        sources = [self._source(i, h) for i, h in enumerate(hits, 1)]
        facts = ans.answer if lookup_answered else ""
        reply = self._chat(self._messages(question, ents, sources, facts), ans)
        # LLM down or timed out: fall through to the quoted passages below instead of failing.
        text, used = ("", []) if reply is None else self._validate(reply, len(sources))
        if text is None and not used:
            sources, text, used = self._retry_on_top_document(question, ents, hits, sources, facts, ans)
        if text is None and not used:            # model said NO_ANSWER
            if not lookup_answered:
                ans.status = "no_answer"
                ans.answer = ("The retrieved CMS documents do not answer this question. "
                              "Closest sources are listed below.")
                ans.citations = [s["citation"] for s in sources[:3]]
            return
        if not used:                              # no valid citation: quote passages instead
            text = "The most relevant passages I found:\n" + "\n".join(
                f"[{s['n']}] {s['label']}: {s['snippet']}" for s in sources[:3])
            used = [s["n"] for s in sources[:3]]
            ans.debug["fallback"] = "extractive"
        ans.citations = [{**sources[n - 1]["citation"], "index": i} for i, n in enumerate(used, 1)]
        ans.answer = (facts + "\n\n" + text).strip() if facts else text

    def _chat(self, messages: list[dict], ans: Answer) -> str | None:
        try:
            return self.llm.chat(messages)
        except Exception as e:
            log.warning("LLM call failed: %s: %s", type(e).__name__, e)
            ans.debug["llm_error"] = type(e).__name__
            return None

    def _retry_on_top_document(self, question, ents, hits, sources, facts, ans):
        """Retrieval was confident (the gate passed) but the model said NO_ANSWER. An 8B model does this
        more often as the prompt grows, even when the answer is in it, so ask once more with only the
        top document's passages. Out-of-scope questions never get here: the gate stops them first."""
        top = [h for h in hits if h["doc_key"] == hits[0]["doc_key"]][:max(self.focus_passages, 1)]
        if len(top) == len(hits):
            return sources, None, []
        retry = [self._source(i, h) for i, h in enumerate(top, 1)]
        reply = self._chat(self._messages(question, ents, retry, facts), ans)
        text, used = (None, []) if reply is None else self._validate(reply, len(retry))
        if text is None and not used:
            return sources, None, []
        ans.debug["retry"] = "top_document"
        return retry, text, used

    @staticmethod
    def _other_guides(question: str) -> list[str]:
        """A question that names one program should not be answered from the other program's guide:
        OPD and WISeR use different clocks (2 business vs 2 calendar days for expedited review)."""
        named = [p for p, rx in _PROGRAM_RE.items() if rx.search(question)]
        return [f"GUIDE:{p}" for p in _PROGRAM_RE if p not in named] if len(named) == 1 else []

    def _confidence(self, question: str, hits: list[dict]) -> tuple[float, float | None]:
        terms = {_stem(t) for t in query_terms(question)
                 if t.lower() not in _STATE_WORDS and not re.fullmatch(r"\d{4}[0-9FTU]|[A-V]\d{4}", t)}
        if not hits:
            return 0.0, None
        # Best single-chunk coverage: the question's terms must co-occur in one passage, which
        # separates "capital of Australia" (terms scattered across documents) from real matches.
        best_cov = 0.0
        for h in hits[:3]:
            words = {_stem(w) for w in re.findall(r"[A-Za-z0-9]+", h["text"])}
            covered = sum(any(_word_match(t, w) for w in words) for t in terms)
            best_cov = max(best_cov, covered / len(terms) if terms else 0.0)
        dists = [h["distance"] for h in hits if h.get("distance") is not None]
        return best_cov, (round(min(dists), 3) if dists else None)

    def _source(self, n: int, h: dict) -> dict:
        conn = self._conn()
        states = [r[0] for r in conn.execute("SELECT DISTINCT state FROM doc_states WHERE doc_key=? ORDER BY 1",
                                             (h["doc_key"],))]
        national = h["doc_type"] in ("NCD",) or (h["doc_type"] == "GUIDE" and not states)
        applies = "all states" if national else (", ".join(states) if states else "unknown")
        label = f"{TYPE_LABEL[h['doc_type']]} {h['display_id']}"
        body = h["text"].split("\n", 1)[-1]
        sentences = re.split(r"(?<=[.;])\s+", body)
        return {
            "n": n, "label": label, "body": body, "snippet": " ".join(sentences[:2])[:300],
            "header": f"[{n}] {label} \"{h['title']}\" - {h['section']} (effective {h['effective_date'] or 'n/a'}; "
                      f"applies in: {applies})",
            "citation": {"index": n, "doc_id": label, "title": h["title"], "section": h["section"],
                         "url": h["url"] or "", "effective_date": h["effective_date"] or ""},
        }

    def _messages(self, question: str, ents: Entities, sources: list[dict], facts: str) -> list[dict]:
        parts = [f"Question: {question}",
                 f"State: {ents.state or 'not given'}",
                 f"Date of service: {ents.date_of_service or 'today'}"]
        if facts:
            parts.append("Verified facts from the CMS prior-authorization code lists (already shown to the user; "
                         "do not repeat them, answer the rest of the question):\n" + facts)
        parts.append("Sources:\n\n" + "\n\n".join(f"{s['header']}\n{s['body']}" for s in sources))
        return [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": "\n\n".join(parts)}]

    @staticmethod
    def _validate(reply: str, n_sources: int) -> tuple[str | None, list[int]]:
        reply = (reply or "").strip()
        if not reply or reply.upper().startswith("NO_ANSWER"):
            return None, []
        used: list[int] = []

        def keep(m):
            n = int(m.group(1))
            if 1 <= n <= n_sources:
                if n not in used:
                    used.append(n)
                return m.group(0)
            return ""                       # hallucinated source number: drop it
        text = re.sub(r"\[(\d+)\]", keep, reply)
        renum = {old: new for new, old in enumerate(used, 1)}
        text = re.sub(r"\[(\d+)\]", lambda m: f"[{renum[int(m.group(1))]}]", text)
        return text.strip(), used

    # -- rendering lookups ------------------------------------------------------------------
    def _guide_label(self, program: str, page=None) -> str:
        g = self.guides.get(program)
        name = g["title"] if g else f"{program} program list"
        date_part = f" ({g['effective_date']})" if g and g.get("effective_date") else ""
        return f"{name}{date_part}" + (f", p. {page}" if page else "")

    @staticmethod
    def _tri(v) -> str:
        return {True: "yes", False: "no", None: "unknown"}[v]

    def _finding(self, h: dict, code: str, state: str | None, on: str) -> dict:
        requires = h["code_role"] == "primary" and h["in_effect"] and h["applies_in_state"] is not False
        return {"code": code, "program": h["program_id"], "role": h["code_role"], "category": h["service_category"],
                "policy_refs": h["policy_refs"] or "", "requires_prior_auth": bool(requires),
                "applies_in_state": self._tri(h["applies_in_state"]), "in_effect": bool(h["in_effect"]),
                "effective_start": h["effective_start"] or "", "effective_end": h["effective_end"] or "",
                "source": self._guide_label(h["program_id"], h["source_page"]),
                "url": (self.guides.get(h["program_id"]) or {}).get("url", "")}

    def _code_sentence(self, code: str, fs: list[dict], state: str | None, on: str) -> str:
        if not fs:
            return (f"{code}: not on the OPD or WISeR prior-authorization lists loaded here (data as of "
                    f"{self.data_as_of}), so these programs do not require prior authorization for it. "
                    f"This assistant does not cover Medicare Advantage plans or other prior-authorization programs.")
        out = []
        primary = [f for f in fs if f["role"] == "primary"]
        for f in primary or fs:
            src = f"(source: {f['source']})"
            policy = f"; coverage criteria: {f['policy_refs']}" if f["policy_refs"] else ""
            if f["role"] == "associated":
                out.append(self._associated_sentence(code, f, src))
            elif not f["in_effect"] and f["effective_end"] and f["effective_end"] <= on:
                out.append(f"{code}: no longer requires prior authorization under {f['program']} - it was removed "
                           f"from the list effective {f['effective_end']} {src}.")
            elif not f["in_effect"]:
                out.append(f"{code}: will require prior authorization under {f['program']} for dates of service on "
                           f"or after {f['effective_start']} {src}.")
            elif f["program"] == "OPD":
                out.append(f"{code}: YES - requires prior authorization under the OPD program when furnished in a "
                           f"hospital outpatient department, in every state, for dates of service on or after "
                           f"{f['effective_start']} (category: {f['category']}) {src}. Physician offices and ASCs are "
                           f"not part of the OPD program.")
            elif f["applies_in_state"] == "yes":
                out.append(f"{code}: YES - in {state}, it is subject to prior authorization (or pre-payment review) "
                           f"under the WISeR model for dates of service on or after {f['effective_start'] or '2026-01-15'} "
                           f"({self._short(f['category'])}{policy}) {src}.")
            elif f["applies_in_state"] == "no":
                out.append(f"{code}: NO in {state} - it is a WISeR model service, and WISeR applies only in "
                           f"{', '.join(WISER_STATES)} {src}.")
            else:
                out.append(f"{code}: DEPENDS ON STATE - it is a WISeR model service ({self._short(f['category'])}"
                           f"{policy}), which requires prior authorization or pre-payment review only in "
                           f"{', '.join(WISER_STATES)}. Tell me the state to confirm {src}.")
        return "\n".join(out)

    @staticmethod
    def _associated_sentence(code: str, f: dict, src: str) -> str:
        if f["program"] == "OPD":
            return (f"{code}: no separate prior authorization - it is on the OPD associated codes list "
                    f"({f['category']}). Associated claims in the hospital outpatient setting are not paid if the "
                    f"related service that required prior authorization is not paid {src}.")
        return (f"{code}: no separate prior authorization - it is a WISeR associated code "
                f"({PriorAuthAssistant._short(f['category'])}). Associated claims are paid only if the primary WISeR "
                f"service is affirmed in prior authorization or approved in pre-payment review {src}.")

    @staticmethod
    def _short(category: str) -> str:
        return re.sub(r"\s*\((?:NCD|LCD)[^)]*\)", "", category).strip()

    def _category_applies(self, c: dict, state: str | None):
        if c["program"] == "OPD":
            return True
        return None if not state else state in WISER_STATES

    def _category_sentence(self, c: dict, state: str | None, on: str) -> str:
        codes = ", ".join(c["codes"][:12]) + (" ..." if len(c["codes"]) > 12 else "")
        src = f"(source: {self._guide_label(c['program'])})"
        if c["program"] == "OPD":
            return (f"{c['category']}: requires prior authorization under the OPD program when performed in a "
                    f"hospital outpatient department, in every state, since {c['start']} (codes: {codes}) {src}.")
        applies = self._category_applies(c, state)
        policy = f"; criteria: {c['policy_refs']}" if c["policy_refs"] else ""
        if applies:
            return (f"{self._short(c['category'])}: in {state}, subject to prior authorization or pre-payment review "
                    f"under the WISeR model since {c['start'] or '2026-01-15'} (codes: {codes}{policy}) {src}.")
        if applies is False:
            return (f"{self._short(c['category'])}: WISeR model service, not required in {state} - WISeR applies "
                    f"only in {', '.join(WISER_STATES)} {src}.")
        return (f"{self._short(c['category'])}: WISeR model service (codes: {codes}{policy}); prior authorization "
                f"or pre-payment review applies only in {', '.join(WISER_STATES)} {src}.")

    def _related_docs(self, code: str, findings: list[dict]) -> set[str]:
        """Documents that govern a code: program guide, WISeR's named NCD/LCD, billing
        articles listing the code, and the LCDs those articles belong to."""
        conn = self._conn()
        keys = set()
        for f in findings:
            keys.add(f"GUIDE:{f['program']}")
            for ref in (f.get("policy_refs") or "").split(";"):
                ref = ref.strip()
                if ref.startswith("NCD "):
                    keys.add("NCD:" + ref[4:])
                elif ref.startswith("LCD "):
                    keys.add("LCD:" + ref[4:])
        arts = [r[0] for r in conn.execute("SELECT DISTINCT doc_key FROM doc_codes WHERE code=? AND "
                                           "code_system='HCPCS'", (code,))]
        keys.update(arts)
        if arts:
            ph = ",".join("?" * len(arts))
            keys.update(r[0] for r in conn.execute(
                f"SELECT related_doc_key FROM v_doc_links WHERE doc_key IN ({ph})", arts))
        existing = {r[0] for r in conn.execute(
            f"SELECT doc_key FROM documents WHERE doc_key IN ({','.join('?' * len(keys))})", list(keys))} if keys else set()
        return existing
