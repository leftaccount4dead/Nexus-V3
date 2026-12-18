"""Message deduplication + per-endpoint rate-limit tracking.

Ported from zipp (__framework__/managers/ratelimiter/__init__.py):
- MessageDeduplicator: skip already-processed message ids (prevents
  double command invocation when on_message + on_message_edit both fire,
  or after a reconnect replay).
- RateLimiter: minimal async-friendly bucket tracker. Records
  X-RateLimit-* headers from core.api responses and lets callers check
  `wait_for(endpoint)` before hammering an endpoint.
"""

import time
from collections import defaultdict


class MessageDeduplicator:
    def __init__(self, ttl: float = 60.0):
        self._seen: dict = {}
        self._ttl = ttl

    def is_duplicate(self, message_id) -> bool:
        now = time.monotonic()
        key = str(message_id)
        # opportunistic prune
        if len(self._seen) > 5000:
            cutoff = now - self._ttl
            self._seen = {k: v for k, v in self._seen.items() if v > cutoff}
        last = self._seen.get(key)
        if last is not None and now - last < self._ttl:
            return True
        self._seen[key] = now
        return False


class RateLimiter:
    def __init__(self):
        self.buckets: dict = defaultdict(dict)

    def update_from_headers(self, endpoint: str, headers: dict):
        if not headers:
            return
        get = (lambda k, d=None: headers.get(k, headers.get(k.lower(), d)))
        try:
            self.buckets[endpoint] = {
                "limit": int(get("X-RateLimit-Limit", 1)),
                "remaining": int(get("X-RateLimit-Remaining", 1)),
                "reset_after": float(get("X-RateLimit-Reset-After", 0)),
                "reset_at": time.monotonic() + float(get("X-RateLimit-Reset-After", 0)),
            }
        except (TypeError, ValueError):
            pass

    def wait_time(self, endpoint: str) -> float:
        bucket = self.buckets.get(endpoint)
        if not bucket:
            return 0.0
        if bucket.get("remaining", 1) <= 0:
            return max(0.0, bucket.get("reset_at", 0) - time.monotonic())
        return 0.0


_global_deduplicator = MessageDeduplicator()
_global_rate_limiter = RateLimiter()


def get_deduplicator() -> MessageDeduplicator:
    return _global_deduplicator


def get_rate_limiter() -> RateLimiter:
    return _global_rate_limiter
