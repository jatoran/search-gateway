import time
from typing import Dict


class CircuitBreaker:
    def __init__(self, failure_threshold: int = 5, cooldown_sec: int = 30):
        self.failure_threshold = failure_threshold
        self.cooldown_sec = cooldown_sec
        self.failures: Dict[str, int] = {}
        self.open_until: Dict[str, float] = {}

    def allow(self, provider: str) -> bool:
        if provider == "headless_playwright":
            return True
        until = self.open_until.get(provider)
        if until and time.monotonic() < until:
            return False
        return True

    def record_success(self, provider: str):
        self.failures[provider] = 0
        self.open_until.pop(provider, None)

    def record_failure(self, provider: str):
        cnt = self.failures.get(provider, 0) + 1
        self.failures[provider] = cnt
        if cnt >= self.failure_threshold:
            self.open_until[provider] = time.monotonic() + self.cooldown_sec

    def reset(self, provider: str | None = None):
        """Reset circuit breaker state. If provider is None, reset all."""
        if provider:
            self.failures.pop(provider, None)
            self.open_until.pop(provider, None)
        else:
            self.failures.clear()
            self.open_until.clear()

    def status(self) -> Dict[str, Dict]:
        """Return current state of all tracked providers."""
        now = time.monotonic()
        result = {}
        all_providers = set(self.failures.keys()) | set(self.open_until.keys())
        for p in all_providers:
            until = self.open_until.get(p)
            is_open = bool(until and now < until)
            result[p] = {
                "state": "open" if is_open else "closed",
                "failures": self.failures.get(p, 0),
                "cooldown_remaining_sec": round(until - now, 1) if is_open and until else 0,
            }
        return result


class EscalatingCircuitBreaker:
    """Single-provider breaker with an escalating cooldown ladder.

    Built for upstreams whose failures last minutes to hours (e.g. Reddit) rather
    than brief 5xx blips. It trips after `failure_threshold` consecutive
    failures, then opens for progressively longer windows on each failed half-open
    probe, so a persistent outage is retried less and less often instead of being
    hammered. Any success fully resets it (cooldown ladder and all).

    Ladder (seconds): 5 min -> 1 hr -> 1 hr -> 4 hr -> 12 hr, then held at 12 hr.
    Only one probe is allowed through per cooldown window (half-open), so concurrent
    traffic can neither stampede the upstream nor over-escalate the ladder.
    """

    DEFAULT_LADDER = (300, 3600, 3600, 14400, 43200)

    def __init__(self, failure_threshold: int = 3, ladder=DEFAULT_LADDER):
        self.failure_threshold = failure_threshold
        self.ladder = tuple(ladder)
        self.failures = 0
        self.level = -1            # -1 == closed / not tripped
        self.open_until = 0.0
        self._probe_in_flight = False

    def allow(self) -> bool:
        now = time.monotonic()
        if self.open_until and now < self.open_until:
            return False           # still cooling down
        if self.level >= 0:
            # half-open: let exactly one probe through at a time
            if self._probe_in_flight:
                return False
            self._probe_in_flight = True
        return True

    def record_success(self) -> None:
        self.failures = 0
        self.level = -1
        self.open_until = 0.0
        self._probe_in_flight = False

    def record_failure(self) -> None:
        now = time.monotonic()
        if self.level < 0:
            # pre-trip accumulation
            self.failures += 1
            if self.failures >= self.failure_threshold:
                self.level = 0
                self.open_until = now + self.ladder[0]
        elif self._probe_in_flight:
            # the half-open probe failed -> escalate one rung (held at the top)
            self._probe_in_flight = False
            self.level = min(self.level + 1, len(self.ladder) - 1)
            self.open_until = now + self.ladder[self.level]
        # else: a straggler failure while already open -> ignore (no escalation)

    def release_probe(self) -> None:
        """End an attempt that proved nothing about upstream health (e.g. a rate limit the
        caller paces on its own): free the half-open probe slot without escalating the
        ladder or resetting it."""
        self._probe_in_flight = False

    def reset(self) -> None:
        self.record_success()

    def cooldown_remaining(self) -> float:
        now = time.monotonic()
        return max(0.0, self.open_until - now) if self.open_until and now < self.open_until else 0.0

    def status(self) -> Dict[str, object]:
        now = time.monotonic()
        is_open = bool(self.open_until and now < self.open_until)
        return {
            "state": "open" if is_open else ("half_open" if self.level >= 0 else "closed"),
            "failures": self.failures,
            "level": self.level,
            "cooldown_sec": self.ladder[self.level] if self.level >= 0 else 0,
            "cooldown_remaining_sec": round(self.open_until - now, 1) if is_open else 0,
        }
