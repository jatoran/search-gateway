import time
from typing import Dict, Optional, Tuple

from gateway.config.config import ClientOverrides, ProviderCatalog, effective_limits


class TokenBucket:
    def __init__(self, rate_per_sec: float, burst: int):
        self.rate = rate_per_sec
        self.capacity = burst
        self.tokens = burst
        self.timestamp = time.monotonic()

    def allow(self) -> bool:
        now = time.monotonic()
        elapsed = now - self.timestamp
        self.timestamp = now
        self.tokens = min(self.capacity, self.tokens + elapsed * self.rate)
        if self.tokens >= 1:
            self.tokens -= 1
            return True
        return False

    def time_to_next_token(self) -> float:
        if self.tokens >= 1:
            return 0.0
        needed = 1 - self.tokens
        return max(0.0, needed / self.rate if self.rate > 0 else 0.0)


class RateLimiter:
    def __init__(self, catalog: ProviderCatalog, overrides: ClientOverrides):
        self.catalog = catalog
        self.overrides = overrides
        self.buckets: Dict[tuple, TokenBucket] = {}
        self.rpm_counters: Dict[tuple, Tuple[int, float]] = {}
        # Optional Redis for multi-replica coordination
        import os
        self._redis = None
        url = os.environ.get("REDIS_URL")
        if url:
            try:  # pragma: no cover
                import redis  # type: ignore
                self._redis = redis.Redis.from_url(url)
            except Exception:
                self._redis = None

    def _effective_limits(self, client_id: str, provider: str) -> Tuple[Optional[float], Optional[float], int, Optional[int]]:
        limits = effective_limits(self.catalog, self.overrides, client_id, provider)
        rps = limits.get("rps")
        rpm = limits.get("rpm")
        burst = limits.get("burst", 10)
        monthly_cap = limits.get("monthly_cap")
        return (float(rps) if rps else None, float(rpm) if rpm else None, int(burst), monthly_cap)

    def check(self, client_id: str, provider: str) -> Tuple[bool, Optional[float], Optional[int]]:
        rps, rpm, burst, _ = self._effective_limits(client_id, provider)
        key = (client_id, provider)
        now = time.monotonic()
        # RPM fixed window
        if rpm:
            if self._redis is not None:  # pragma: no cover
                # Use a rolling 60s window counter per client/provider
                import math
                rkey = f"rl:rpm:{client_id}:{provider}"
                pipe = self._redis.pipeline()
                pipe.incr(rkey, 1)
                pipe.ttl(rkey)
                cnt, ttl = pipe.execute()
                if ttl is None or ttl < 0:
                    self._redis.expire(rkey, 60)
                if float(cnt) > float(rpm):
                    # Approximate remaining via TTL
                    ttl2 = self._redis.ttl(rkey) or 60
                    return False, float(ttl2), None
            else:
                count, window_start = self.rpm_counters.get(key, (0, now))
                if now - window_start >= 60.0:
                    count, window_start = 0, now
                if count + 1 > rpm:
                    return False, max(0.0, 60.0 - (now - window_start)), None
                self.rpm_counters[key] = (count + 1, window_start)
        if rps:
            if self._redis is not None:  # pragma: no cover
                # Approximate token bucket using a leaky bucket counter
                rkey = f"rl:rps:{client_id}:{provider}"
                now_sec = int(time.time())
                # allowance: tokens replenish at rps per sec up to burst
                # store: last_ts and tokens
                last = self._redis.hgetall(rkey)
                if not last:
                    tokens = float(burst)
                    last_ts = now_sec
                else:
                    try:
                        tokens = float(last.get(b"tokens", b"0").decode())
                    except Exception:
                        tokens = float(burst)
                    try:
                        last_ts = int(last.get(b"ts", b"0").decode())
                    except Exception:
                        last_ts = now_sec
                elapsed = max(0, now_sec - last_ts)
                tokens = min(float(burst), tokens + elapsed * float(rps))
                if tokens >= 1.0:
                    tokens -= 1.0
                    self._redis.hset(rkey, mapping={"tokens": tokens, "ts": now_sec})
                    self._redis.expire(rkey, 60)
                else:
                    # compute delay to next token
                    needed = 1.0 - tokens
                    delay = needed / float(rps) if rps > 0 else 0.0
                    return False, delay, int(time.time() + delay)
            else:
                bucket = self.buckets.get(key)
                if not bucket:
                    bucket = TokenBucket(rate_per_sec=rps, burst=burst)
                    self.buckets[key] = bucket
                if not bucket.allow():
                    delay = bucket.time_to_next_token()
                    return False, delay, int(time.time() + delay)
        return True, None, None

    def next_reset_epoch(self, client_id: str, provider: str) -> Optional[int]:
        key = (client_id, provider)
        if key in self.rpm_counters:
            _, window_start = self.rpm_counters[key]
            remaining = max(0.0, 60.0 - (time.monotonic() - window_start))
            return int(time.time() + remaining)
        return None

    def snapshot(self, client_id: str, provider: str) -> Dict[str, Optional[float]]:
        """Approximate remaining budget counters for UI embedding."""
        rps, rpm, burst, _ = self._effective_limits(client_id, provider)
        snap: Dict[str, Optional[float]] = {"rps_remaining": None, "rpm_remaining": None, "burst_remaining": None}
        key = (client_id, provider)
        if rpm is not None:
            if self._redis is not None:  # pragma: no cover
                cnt = float(self._redis.get(f"rl:rpm:{client_id}:{provider}") or 0)
            else:
                cnt = float(self.rpm_counters.get(key, (0, 0.0))[0])
            snap["rpm_remaining"] = max(0.0, float(rpm) - cnt)
        if rps is not None:
            if self._redis is not None:  # pragma: no cover
                data = self._redis.hgetall(f"rl:rps:{client_id}:{provider}") or {}
                try:
                    tokens = float(data.get(b"tokens", b"0").decode())
                except Exception:
                    tokens = 0.0
            else:
                bucket = self.buckets.get(key)
                tokens = float(bucket.tokens) if bucket else float(burst or 0)
            snap["rps_remaining"] = max(0.0, float(int(tokens)))
            if burst is not None:
                snap["burst_remaining"] = max(0.0, float(int((burst or 0) - tokens)))
        return snap
