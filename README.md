# Nexus AI: Medicare Prior-Authorization Assistant

Nexus AI answers two questions that provider offices ask every day:

1. **Does this service need prior authorization under Original Medicare, here and now?**
2. **What do the coverage policies require for it?**

It answers from public CMS documents only: the Medicare Coverage Database (NCDs, LCDs,
billing and coding Articles), the prior-authorization code lists of the hospital
outpatient department (OPD) program and the WISeR model, and both programs' operational
guides. Every answer cites its source document, section or page, and effective date. When the
documents do not support an answer, it says so instead of guessing.

```
POST /ask  {"question": "Does 64568 need prior auth?", "state": "OH"}

64568: YES - in OH, it is subject to prior authorization (or pre-payment review) under the
WISeR model for dates of service on or after 2026-01-15 (Vagus Nerve Stimulation; coverage
criteria: NCD 160.18) (source: WISeR Provider and Supplier Operational Guide (v7.0), p. 43).
```

Follow-ups keep the context: after the question above, `"what about New York?"` returns
*NO in NY - WISeR applies only in AZ, NJ, OH, OK, TX, WA*.

> Informational tool built on public CMS data. It is not a coverage determination and does not
> cover Medicare Advantage plans.

## Architecture

```mermaid
flowchart LR
    C[Client] -->|HTTP JSON| G[Go gateway :8080<br/>per-IP rate limit, validation,<br/>request IDs, deadlines]
    G -->|gRPC + health| E[Python engine :50051]
    subgraph Engine
      E --> R{Router<br/>rules, no LLM}
      R -->|codes / service| S[(SQLite<br/>PA code lists)]
      R -->|policy questions| H[Hybrid retrieval<br/>FTS5 BM25 + Chroma vectors<br/>RRF, state filter]
      H --> L[LLM synthesis<br/>numbered sources,<br/>citation check, refusal]
    end
    E <-->|history, locks, cache, request log| Redis[(Redis)]
    L --> O[Ollama llama3.1]
```

| Layer | What it does | Why |
|---|---|---|
| **Go gateway** (Gin) | Token bucket per client IP, body size and field validation, `X-Request-ID` passed to the engine as gRPC metadata, 90 s deadline, gRPC status mapped to HTTP (400/429/503/504/502), `/healthz` backed by the gRPC health service, graceful shutdown | Keeps abuse handling and API contracts out of the Python service |
| **Router** | Regex rules pull CPT/HCPCS codes, state, date of service and intent from the question | Choosing the data source must be predictable and testable, so no LLM is involved |
| **Code lookup** | SQL over the CMS lists: program, primary vs associated code, state scope (WISeR = 6 states), effective dates (e.g. 64492 removed 2024-08-16) | "Does X need prior auth" has an exact answer, so it never goes through the LLM |
| **Hybrid retrieval** | SQLite FTS5 (BM25) + ChromaDB vectors fused with Reciprocal Rank Fusion; filtered to policies whose MAC covers the state; scoped to the documents that govern the code when one is given | Codes and NCD numbers need keyword match; paraphrased questions need vectors |
| **Grounded generation** | Prompt with numbered sources; citations outside the source list are removed, an answer with no valid citation falls back to quoting passages, weak retrieval or `NO_ANSWER` means a refusal | Cuts unsupported claims, which matters in a healthcare setting |
| **Redis** | Session history and context (atomic MULTI/EXEC), per-session lock, versioned answer cache, request-log stream | Follow-ups, no lost writes, repeat questions answered from cache |

Details: [nexus_ai_architecture.md](nexus_ai_architecture.md).

## Data

| Source | Loaded |
|---|---|
| Medicare Coverage Database (data as of 2026-11-16) | 851 LCDs, 1,135 Articles, 357 NCDs; 17,319 Article-to-HCPCS links; contractor-to-state mapping |
| OPD Operational Guide (2026-03-02) | 53 prior-auth codes (8 categories), 193 associated codes, guide text |
| WISeR Operational Guide v7.0 (2026-07-24) | 41 prior-auth codes (13 categories, each tied to its NCD/LCD), 379 associated codes, guide text |
| Index | 21,647 chunks, MiniLM (all-MiniLM-L6-v2) embeddings + FTS5 |

The code lists exist only as PDFs, so they go through a reviewed CSV (code, category,
source page) before loading. CPT descriptors are AMA-licensed, so only code numbers are
stored and `data/` is git-ignored. See [ai-engine/coverage_kb/README.md](ai-engine/coverage_kb/README.md).

## Evaluation

[ai-engine/eval/questions.jsonl](ai-engine/eval/questions.jsonl) has three splits:

- **dev** (60): 24 code lookups, 8 service lookups, 20 policy questions with gold documents (gold pages
  for the guides) and 1-6 hand-written required facts each, and 8 out-of-scope questions. Every change
  was developed against this split.
- **held-out v1** (12 policy questions): written after the retrieval focus below was chosen. Its
  failures were then used to fix routing, so it is no longer a clean test.
- **held-out v2** (12 policy questions): written before the routing fixes and not looked at while
  making them. Its first result is the clean number; later changes are measured on dev.

Correctness means the answer contains every required fact (regex alternatives written from the gold
page, e.g. "2 calendar days" for WISeR expedited review, "4 sessions per spinal region in a rolling
12 months" for epidural steroid injections in Arizona) and none of the question's "must not say"
patterns; a refusal counts as wrong. "Facts in retrieved passages" checks the passages given to the
LLM, which separates retrieval misses from generation errors.

Llama 3.1 8B, hybrid retrieval; cells are dev / held-out v1 / held-out v2:

| | No focus | Focus | + routing fixes | + NO_ANSWER retry, prompt (current) |
|---|---|---|---|---|
| Required facts in retrieved passages | 65% / 50% / - | 95% / 67% / - | 95% / 83% / 83% | 95% / 83% / 100%\* |
| Required facts in answers | 71% / 47% / - | 86% / 60% / - | 83% / 73% / 69% | 86% / 87% / 100%\* |
| **Fully correct answers** | 60% / 42% / - | 85% / 50% / - | 80% / 67% / **67%** | **80% / 83%** / 100%\* |
| False refusals on answerable dev questions | 0% | 0% | 5% | 0% |
| Latency, answers that call the LLM p50 / p95 | 1.3 s / 2.8 s | 1.8 s / 3.2 s | 1.3 s / 3.0 s | 1.2 s / 3.2 s |

\* Held-out v2 was clean only for its first run (**67%**, bold): its failures were then read while
making the last column's changes, two of which (service questions without a "prior auth" keyword now
search the coverage text) fix two of its questions directly. The later 100% is reported for
completeness, not as a generalisation result.

Unchanged across all columns: route accuracy and code/service lookup accuracy 100% (dev), first-pass
retrieval hit@1 / hit@5 / MRR 75% / 95% / 0.83 (dev), all 8 out-of-scope questions declined, every
policy answer cites a source, code lookups under 1 ms at p50.

**Focus** is a second retrieval pass inside the two best documents. Before it, most wrong answers were
retrieval misses: the right LCD ranked first, but a long LCD has dozens of similar passages and the
one holding the numeric criteria (AHI 15-65, 12 weeks of conservative care) ranked below the others
and was cut by the two-passages-per-document cap. Re-ranking only that document's passages against
the question brings it back, at the cost of about 0.1 s of retrieval and a longer prompt
(about 1,300 words of sources instead of 660). Of the variants tried on dev (more passages overall,
neighbouring passages, in-document re-ranking, both), in-document re-ranking gave the most
facts per word of context.

**Routing fixes**, from the held-out v1 failures: a service category now needs a match on a word that
names the procedure, not only on context words ("cochlear implant" had matched *Implanted Spinal
Neurostimulators*); eligibility questions ("how old", "what score", "qualifies") search the coverage
criteria instead of stopping at the prior-authorization lookup; and a question that names one
program (OPD or WISeR) is not answered from the other program's guide.

**NO_ANSWER retry and prompt.** With ten sources in the prompt the 8B model sometimes replied
NO_ANSWER although the passage with the answer was there (5 of 12 wrong answers in the previous
column). When retrieval was confident (the refusal gate passed) and the model still says NO_ANSWER,
the engine asks once more with only the top document's passages; the prompt now also asks for the
exact numbers the sources give. Out-of-scope questions never reach the model, and all 8 are still
declined. A service named without a prior-auth keyword now goes to the coverage search instead of
stopping at the lookup.

**Robustness.** Answers are capped at 512 tokens and each LLM call at 40 s (`OLLAMA_TIMEOUT`), so an
answer plus one retry fits the gateway's 90 s limit; one eval question had hung for 120 s with the
model repeating itself. If the LLM fails or times out, the engine returns the retrieved passages with
citations instead of an error, and does not cache that answer.

**Where it still fails** (current column): 4 dev answers leave out a required fact that is in the
passages (p05 Doppler ultrasound, p09 the seizure indication, p13 "4 sessions", p17 "urge"
incontinence), and 2 held-out v1 questions are retrieval misses (the CPAP question retrieves local
LCDs instead of NCD 240.4; the WISeR 45-day documentation window is not retrieved). Prompt changes
move individual answers both ways: this round fixed p03 and p15 and lost p05 and p17, and with 20 dev
questions one answer is 5 points.

Local run on an RTX 5070 Ti with Ollama, model loaded before timing. Gemma 4 12B, run without focus,
answered 70% of dev questions correctly against Llama's 60%, but with a p95 of 5.6 s; Llama 3.1 8B is
the default. The refusal threshold (share of question terms found in one retrieved passage, 0.6)
was tuned on the dev split. Twelve-question held-out sets are small: one question is 8 points.

```bat
cd ai-engine
python -m eval.run_eval                                   :: hybrid retrieval, LLM stubbed
python -m eval.run_eval --llm ollama --heldout            :: full answers, both splits
python -m eval.run_eval --llm ollama --heldout --focus-docs 0   :: ablation: no second pass
```

## Run it

**Windows, local** (Python 3.10+, Go 1.25, Redis, [Ollama](https://ollama.com) with `ollama pull llama3.1`):

```bat
python -m venv venv & venv\Scripts\activate
pip install -r ai-engine\requirements-dev.txt
cd ai-engine
coverage_kb\build_all.bat           :: once: CMS files in data\cms\raw -> data\cms (see coverage_kb README)
python main.py                      :: engine on :50051
:: second terminal
cd backend-go & go run .            :: gateway on :8080
```

```powershell
Invoke-RestMethod -Method Post -Uri http://localhost:8080/ask -ContentType application/json `
  -Body '{"question":"Does 64493 need prior auth and what documentation is required?","state":"OH","session_id":"demo"}'
```

**Docker:** build the knowledge base once (above), start Ollama on the host, then
`docker compose up --build`.

**Web UI:** open <http://localhost:8080>. The gateway serves a small chat page (plain HTML/CSS/JS
embedded in the Go binary with `go:embed`, no build step) that calls `POST /ask`: code lookups render
as structured cards, policy answers link each `[n]` to its source, refusals are shown as such, and
each reply shows its route, latency and request ID. Follow-up questions share the page's session ID.
The page is served with a strict Content-Security-Policy and inserts server text only as text nodes.

## Tests and CI

| Suite | Count | Covers |
|---|---|---|
| `ai-engine/coverage_kb/tests` | 11 | MCD ZIP parsing, PDF code extraction (both CMS layouts), reviewed-CSV loading, effective dates, indexing, state filter, in-document second pass |
| `ai-engine/tests` | 54 | entity rules, every route, citation validation, refusal, follow-ups, cache, lock serialisation, history race regression, gRPC contract, health, error mapping, eval answer scoring, routing fixes, NO_ANSWER retry, LLM failure fallback |
| `backend-go` | 9 | validation, per-client rate limit and `X-Forwarded-For` spoofing, request ID propagation, gRPC to HTTP mapping, health, embedded UI + CSP |

GitHub Actions ([.github/workflows/ci.yml](.github/workflows/ci.yml)) runs all three suites (Python with a Redis
service, Go with `-race`) and checks that the generated gRPC stubs match `proto/nexus.proto`.

## Limitations

- Original Medicare only: OPD and WISeR prior authorization plus MCD coverage policies. No
  Medicare Advantage, DMEPOS lists or commercial payers.
- LCD and Article attachments are not in the MCD download; questions answered only by an
  attachment are declined.
- Some LCD revisions in the download take effect after today; answers show the effective
  date of the version used.
- The CMS data is a snapshot. Rebuild with `build_all.bat` after a new MCD release or guide
  version, then restart the engine (the cache key includes the data version).
