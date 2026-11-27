"""Redis-backed session state, answer cache and request log.

Keys
  chat:{sid}          list   last N turns (JSON), trimmed atomically, expires after SESSION_TTL
  ctx:{sid}           hash   entities carried across turns (state, last codes)
  lock:chat:{sid}     lock   one in-flight request per session
  cache:answer:{hash} string full response, keyed by question + resolved entities + data version
  nexus:requests      stream request log (route, latency, cache hit) for monitoring and eval

Fix for the earlier race: history used to be pushed to a queue and written by
a background worker *after* the session lock was released, so a fast follow-up
request could read history that did not yet contain the previous turn. Writes
now happen inside the lock, in one MULTI/EXEC transaction (RPUSH + LTRIM +
EXPIRE), before the lock is released.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import time

import redis
from redis.exceptions import LockError

log = logging.getLogger("nexus.memory")


class SessionStore:
    def __init__(self, client: redis.Redis | None = None, max_turns: int = 10,
                 session_ttl: int = 7 * 24 * 3600, cache_ttl: int = 6 * 3600, log_maxlen: int = 10_000):
        self.r = client or redis.Redis(
            host=os.getenv("REDIS_HOST", "localhost"), port=int(os.getenv("REDIS_PORT", "6379")),
            db=int(os.getenv("REDIS_DB", "0")), decode_responses=True, socket_timeout=5,
        )
        self.max_turns = max_turns
        self.session_ttl = session_ttl
        self.cache_ttl = cache_ttl
        self.log_maxlen = log_maxlen

    # -- locking --------------------------------------------------------------
    def lock(self, session_id: str, timeout: int = 90, blocking_timeout: float = 5):
        return self.r.lock(f"lock:chat:{session_id}", timeout=timeout, blocking_timeout=blocking_timeout)

    @staticmethod
    def release(lock) -> None:
        try:
            lock.release()
        except LockError:
            # The lock expired while we were working (very slow LLM call); another request may
            # already hold it, and redis-py refuses to release a lock we no longer own. Good.
            log.warning("session lock expired before release")

    # -- history and context --------------------------------------------------
    def get_history(self, session_id: str) -> list[dict]:
        return [json.loads(m) for m in self.r.lrange(f"chat:{session_id}", 0, -1)]

    def append_turn(self, session_id: str, question: str, answer: str) -> None:
        key = f"chat:{session_id}"
        with self.r.pipeline(transaction=True) as p:
            p.rpush(key, json.dumps({"role": "user", "content": question}),
                    json.dumps({"role": "assistant", "content": answer}))
            p.ltrim(key, -2 * self.max_turns, -1)
            p.expire(key, self.session_ttl)
            p.execute()

    def get_context(self, session_id: str) -> dict:
        ctx = self.r.hgetall(f"ctx:{session_id}")
        for k in ("codes", "cats"):
            if k in ctx:
                ctx[k] = json.loads(ctx[k])
        return ctx

    def set_context(self, session_id: str, **values) -> None:
        # Lists are always written (an empty list clears the previous topic); empty scalars are skipped.
        values = {k: (json.dumps(v) if isinstance(v, (list, dict)) else v) for k, v in values.items()
                  if isinstance(v, (list, dict)) or v}
        if not values:
            return
        key = f"ctx:{session_id}"
        with self.r.pipeline(transaction=True) as p:
            p.hset(key, mapping=values)
            p.expire(key, self.session_ttl)
            p.execute()

    def clear(self, session_id: str) -> None:
        self.r.delete(f"chat:{session_id}", f"ctx:{session_id}")

    # -- answer cache ---------------------------------------------------------
    @staticmethod
    def cache_key(version: str, **parts) -> str:
        raw = json.dumps({"v": version, **parts}, sort_keys=True)
        return "cache:answer:" + hashlib.sha256(raw.encode()).hexdigest()[:32]

    def cache_get(self, key: str) -> dict | None:
        raw = self.r.get(key)
        if raw is None:
            self.r.incr("stats:cache:miss")
            return None
        self.r.incr("stats:cache:hit")
        return json.loads(raw)

    def cache_put(self, key: str, value: dict) -> None:
        self.r.set(key, json.dumps(value), ex=self.cache_ttl)

    def cache_stats(self) -> dict:
        hit = int(self.r.get("stats:cache:hit") or 0)
        miss = int(self.r.get("stats:cache:miss") or 0)
        return {"hit": hit, "miss": miss, "hit_rate": round(hit / (hit + miss), 3) if hit + miss else None}

    # -- request log ----------------------------------------------------------
    def log_request(self, **fields) -> None:
        try:
            self.r.xadd("nexus:requests", {k: str(v) for k, v in fields.items()},
                        maxlen=self.log_maxlen, approximate=True)
        except redis.RedisError as e:   # monitoring must never break a request
            log.warning("request log failed: %s", e)

    def ping(self) -> bool:
        try:
            return bool(self.r.ping())
        except redis.RedisError:
            return False


def now_ms() -> int:
    return int(time.time() * 1000)
