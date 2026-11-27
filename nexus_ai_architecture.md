# Nexus AI: Architecture

## 1. Request path

```mermaid
sequenceDiagram
    participant C as Client
    participant G as Go gateway
    participant E as Python engine
    participant R as Redis
    participant S as SQLite (coverage.db)
    participant V as Chroma
    participant L as Ollama

    C->>G: POST /ask {question, session_id, state?, date_of_service?}
    G->>G: per-IP token bucket, validate, X-Request-ID
    G->>E: Predict (gRPC, deadline 90 s, metadata x-request-id)
    E->>R: acquire lock:chat:{sid}
    E->>R: HGETALL ctx:{sid}  (state / codes from earlier turns)
    E->>E: entities + route (rules)
    E->>R: GET cache:answer:{hash}
    alt cache miss
        E->>S: prior-auth lookup (code_lookup / service_lookup)
        E->>S: BM25 (FTS5) candidates
        E->>V: vector candidates
        E->>E: RRF fuse, state filter, confidence gate
        E->>L: numbered sources -> answer with [n] citations
        E->>E: validate citations / refuse
        E->>R: SET cache:answer:{hash} EX 6h
    end
    E->>R: MULTI RPUSH+LTRIM+EXPIRE chat:{sid}; HSET ctx:{sid}; EXEC
    E->>R: release lock;  XADD nexus:requests
    E-->>G: InferenceResponse (answer, citations, code_findings, route, cached, latency)
    G-->>C: JSON (+ gateway latency, request_id)
```

## 2. Components

### 2.1 Go gateway (`backend-go/`)

| Concern | Implementation |
|---|---|
| Rate limiting | `IPRateLimiter`: one `x/time/rate` bucket per client IP (`RATE_LIMIT_RPS`, `RATE_LIMIT_BURST`), idle clients evicted every minute. Earlier versions used one global bucket at 1 request/s, so one client could block everybody. `X-Forwarded-For` is trusted only from `TRUSTED_PROXIES`, which stops clients from dodging the limit with spoofed IPs |
| Validation | 16 KB body limit; question 1 to 2000 characters; `state` two letters; `date_of_service` YYYY-MM-DD; `session_id` `[A-Za-z0-9_.:-]{1,64}` |
| Tracing | `X-Request-ID` (client value if well-formed, else random) goes to the engine as gRPC metadata and appears in both services' logs |
| Errors | gRPC `InvalidArgument`→400, `ResourceExhausted`→429, `Unavailable`→503, `DeadlineExceeded`→504, other→502 (no internal text leaked) |
| Health | `/healthz` calls the standard `grpc.health.v1` service on the engine |
| Lifecycle | `grpc.NewClient` (lazy connect, automatic reconnect), graceful HTTP shutdown on SIGTERM |

### 2.2 Engine (`ai-engine/`)

| Module | Role |
|---|---|
| `main.py` | gRPC server (thread pool), health service, maps `invalid`/`busy`/`error` to gRPC codes |
| `entities.py` | Codes (CPT Category I/II/III, HCPCS Level II), state (names, or two-letter codes after a preposition so "PA" for prior auth is not read as Pennsylvania), dates, intent |
| `assistant.py` | Routing, lookups, scoped hybrid retrieval, prompt, citation validation, refusal, follow-up carry-over, cache keys |
| `memory.py` | Redis session store, lock, cache, request log |
| `llm.py` | Ollama client (temperature 0); `ScriptedLLM` for tests |
| `coverage_kb/` | Offline pipeline: CMS downloads → SQLite + FTS5 + Chroma (see its README) |
| `eval/` | 60-question benchmark and runner |

**Routes**

| Route | Trigger | Answer |
|---|---|---|
| `code_lookup` | Question contains CPT/HCPCS codes | One line per code from SQL: program, state scope, effective dates, primary vs associated, source page. If it also asks about requirements, retrieval is limited to the governing documents: program guide, the NCD/LCD that WISeR names, Articles that list the code, and those Articles' LCDs |
| `service_lookup` | A service name matches a CMS category (aliases: Botox, kyphoplasty, nose job, ...) and the question asks about prior auth | Same, per category |
| `policy_search` | Everything else | Hybrid retrieval over all documents applicable in the state, then the LLM |

**Grounding and refusal**

1. *Retrieval gate*: if no single top-3 passage contains at least 60% of the question's content
   terms, and the closest vector is farther than 0.6 cosine distance, the engine declines without calling the LLM.
2. *Model refusal*: the prompt asks for `NO_ANSWER` when the sources are insufficient.
3. *Citation check*: `[n]` outside the source list is removed, citations are renumbered, and an
   answer without any valid citation is replaced by quoted passages.

**State filtering.** LCDs and Articles carry the states of their MAC jurisdiction (from
`contractor_jurisdiction`; NY/CA sub-regions mapped to NY/CA). NCDs are national. A
question about Ohio never cites a Palmetto or Novitas LCD.

### 2.3 Redis keys

| Key | Type | Purpose |
|---|---|---|
| `chat:{sid}` | list | last 10 turns, trimmed and expired in one MULTI/EXEC |
| `ctx:{sid}` | hash | state, codes, service categories carried into follow-ups |
| `lock:chat:{sid}` | lock | one in-flight request per session (timeout 90 s, wait 5 s → `busy`) |
| `cache:answer:{sha256}` | string | full response; key = question + resolved state/date/codes/categories + data version + prompt version + model |
| `stats:cache:hit/miss` | counter | cache hit rate |
| `nexus:requests` | stream | route, status, latency, cache flag per request (capped at about 10k) |

**Race condition fixed.** The previous design pushed history writes to a queue drained by a
background thread *after* the session lock was released. A quick follow-up could therefore read
history without the previous turn. Writes now happen inside the lock, atomically.
`tests/test_assistant.py::test_history_written_before_lock_release` and
`test_concurrent_requests_same_session_are_serialized` are the regression tests.

**Cache correctness.** The answer prompt contains only the question, the resolved entities and
the sources; chat history is used only to resolve entities. So the cache key (question and
resolved entities) fully determines the answer. Rebuilding the data changes `indexed_at`, which
is part of the key.

### 2.4 Data stores

| Store | Content |
|---|---|
| `data/cms/coverage.db` (SQLite) | documents, sections, chunks, `chunks_fts` (FTS5), doc→states, doc→codes, doc links, PA programs/categories/codes, source files with SHA-256, meta (data as of, embedder) |
| `data/cms/chroma/` | `cms_policy` collection, cosine, metadata: doc key, type, section, effective date |

The serving path opens SQLite read-only with one connection per worker thread, and shares one
Chroma collection and embedder.

## 3. Deployment

`docker-compose.yml`: `redis` (AOF, healthcheck) → `ai-engine` (gRPC health probe, mounts
`data/cms`, reaches Ollama on the host) → `gateway` (:8080, waits for a healthy engine).

## 4. Known limitations

- The refusal threshold was tuned on the evaluation set itself; it needs a held-out set.
- Single engine process; the SQLite and Chroma files are local. Horizontal scaling would put Chroma
  behind its server mode and share Redis (sessions, locks and cache are already external).
- No authentication on the gateway (intended to sit behind an API gateway or VPN).
