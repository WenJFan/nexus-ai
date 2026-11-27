"""Concurrent load test against the gateway (replaces the old test_concurrent*.py,
which called the retired Flask endpoint on :5000).

    python scripts/load_test.py --requests 40 --concurrency 8
    python scripts/load_test.py --same-session         # exercises the per-session lock
    python scripts/load_test.py --requests 40 --repeat  # same question: measures the answer cache

Reports status counts, cache hits and latency percentiles. Note the gateway
rate limit (RATE_LIMIT_RPS / RATE_LIMIT_BURST) applies per client IP, so expect
429s unless you raise it for the test.
"""
from __future__ import annotations

import argparse
import json
import statistics
import time
import urllib.error
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

QUESTIONS = [
    ("Does 64493 need prior authorization?", None),
    ("Does 64568 require prior authorization?", "OH"),
    ("Do epidural steroid injections need prior auth?", "TX"),
    ("How long is an OPD provisional affirmation valid?", None),
    ("What documentation is needed for facet joint radiofrequency ablation?", "OH"),
    ("Is kyphoplasty subject to prior authorization?", "NJ"),
]


def call(url: str, question: str, state: str | None, session: str) -> tuple[int, dict, float]:
    body = {"question": question, "session_id": session}
    if state:
        body["state"] = state
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return r.status, json.loads(r.read()), time.perf_counter() - t0
    except urllib.error.HTTPError as e:
        return e.code, {}, time.perf_counter() - t0
    except Exception as e:  # connection refused, timeout
        return 0, {"error": str(e)}, time.perf_counter() - t0


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://localhost:8080/ask")
    ap.add_argument("--requests", type=int, default=24)
    ap.add_argument("--concurrency", type=int, default=6)
    ap.add_argument("--same-session", action="store_true")
    ap.add_argument("--repeat", action="store_true", help="send the same question every time")
    args = ap.parse_args()

    def job(i: int):
        q, st = QUESTIONS[0] if args.repeat else QUESTIONS[i % len(QUESTIONS)]
        return call(args.url, q, st, "load-same" if args.same_session else f"load-{i}")

    t0 = time.perf_counter()
    with ThreadPoolExecutor(args.concurrency) as pool:
        results = list(pool.map(job, range(args.requests)))
    wall = time.perf_counter() - t0

    codes = Counter(code for code, _, _ in results)
    ok = [(b, s) for code, b, s in results if code == 200]
    lat = sorted(s * 1000 for _, s in ok)
    cached = sum(1 for b, _ in ok if b.get("cached"))
    print(f"requests={args.requests} concurrency={args.concurrency} wall={wall:.1f}s "
          f"throughput={args.requests / wall:.1f} req/s")
    print("HTTP status:", dict(codes))
    if lat:
        p95 = lat[min(len(lat) - 1, int(0.95 * len(lat)))]
        print(f"latency ms: p50={statistics.median(lat):.0f} p95={p95:.0f} max={lat[-1]:.0f}")
        print(f"cache hits: {cached}/{len(ok)}")
        print("routes:", dict(Counter(b.get('route') for b, _ in ok)))


if __name__ == "__main__":
    main()
