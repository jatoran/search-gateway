"""The Reddit breaker's cooldown ladder (``EscalatingCircuitBreaker``)."""

from gateway.rate_limit.breaker import EscalatingCircuitBreaker


def _trip(b: EscalatingCircuitBreaker) -> None:
    for _ in range(b.failure_threshold):
        b.record_failure()


def test_reddit_ladder_caps_at_thirty_minutes():
    """A block streak must not lock consumers out for hours; the top rung is 30m."""
    b = EscalatingCircuitBreaker(ladder=(300, 900, 1800))
    _trip(b)
    assert b.status()["cooldown_sec"] == 300
    for expected in (900, 1800, 1800, 1800):
        b.open_until = 0.0          # cooldown elapsed -> next call is the half-open probe
        assert b.allow() is True
        b.record_failure()          # probe failed -> climb one rung, held at the top
        assert b.status()["cooldown_sec"] == expected


def test_any_success_rewinds_the_ladder():
    b = EscalatingCircuitBreaker(ladder=(300, 900, 1800))
    _trip(b)
    b.open_until = 0.0
    assert b.allow() is True
    b.record_success()
    assert b.status() == {"state": "closed", "failures": 0, "level": -1,
                          "cooldown_sec": 0, "cooldown_remaining_sec": 0}
    assert b.allow() is True
