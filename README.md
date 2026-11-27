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
    L --> O[Ollama qwen2.5]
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

60 questions in [ai-engine/eval/questions.jsonl](ai-engine/eval/questions.jsonl): 24 code lookups, 8 service lookups,
20 policy questions with gold documents (and gold pages for the guides), and 8 out-of-scope questions.

| Metric | BM25 only, LLM stubbed | Hybrid + qwen2.5 |
|---|---|---|
| Route accuracy | 100% | *run `python -m eval.run_eval --llm ollama`* |
| Code / service lookup accuracy | 100% (32/32) | |
| Retrieval hit@1 / hit@5 / MRR | 65% / 100% / 0.79 | |
| False refusals on answerable policy questions | 0% | |
| Out-of-scope questions declined | 100% (8/8) | |
| Latency p50 / p95 (engine, no LLM) | 0.7 ms / 20 ms | |

The refusal threshold (share of question terms found in one retrieved passage, 0.6) was
tuned on this same set, so these numbers are optimistic; a held-out set is the next step.

```bat
cd ai-engine
python -m eval.run_eval                   :: hybrid retrieval, LLM stubbed
python -m eval.run_eval --llm ollama      :: full answers
```

## Run it

**Windows, local** (Python 3.10+, Go 1.25, Redis, [Ollama](https://ollama.com) with `ollama pull qwen2.5`):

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

## Tests and CI

| Suite | Count | Covers |
|---|---|---|
| `ai-engine/coverage_kb/tests` | 10 | MCD ZIP parsing, PDF code extraction (both CMS layouts), reviewed-CSV loading, effective dates, indexing, state filter |
| `ai-engine/tests` | 32 | entity rules, every route, citation validation, refusal, follow-ups, cache, lock serialisation, history race regression, gRPC contract, health, error mapping |
| `backend-go` | 8 | validation, per-client rate limit and `X-Forwarded-For` spoofing, request ID propagation, gRPC to HTTP mapping, health |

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
