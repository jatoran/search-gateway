"""Provider calls for v2 behind the same gates as v1: catalog ``enabled``, monthly/daily quotas, circuit breaker and
per-client rate limits. Quota reservations still happen per upstream attempt inside the adapters
(``util.quota.upstream_call``), so v1 and v2 share every provider cap, including Brave's 2,000 a month.

A call never raises for provider trouble: it returns a ``CallOutcome`` and appends a routing-trace entry, and the
pipeline moves to its next tier.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional

from gateway.storage.quotas import ProviderQuotaExceeded
from gateway.util.cost import estimate_cost

logger = logging.getLogger("gateway.v2.providers")

REQUEST_LEVEL_STATUSES = {400, 404, 410, 422}


@dataclass
class V2Context:
    """Shared objects from ``create_app``; v2 uses v1's instances so limits and breakers are common."""
    catalog: Any
    overrides: Any
    registry: Any
    quotas: Any
    limiter: Any
    breaker: Any
    maybe_idempotent: Callable[..., Awaitable[Optional[Dict[str, Any]]]]
    save_idempotency: Callable[..., Awaitable[None]]


@dataclass
class CallOutcome:
    ok: bool
    value: Any = None
    status: Optional[int] = None
    error: Optional[str] = None
    retry_after: Optional[int] = None
    entry: Optional[Dict[str, Any]] = None      # this call's routing-trace entry


@dataclass
class CallTrace:
    """Per-request routing trace and spend across every provider call."""
    entries: List[Dict[str, Any]] = field(default_factory=list)
    usd: float = 0.0
    units: Dict[str, float] = field(default_factory=dict)

    def add(self, entry: Dict[str, Any]) -> None:
        self.entries.append(entry)


async def call_provider(ctx: V2Context, pname: str, op: str, client_id: str, request_id: str, trace: CallTrace,
                        fn: Callable[[Any], Awaitable[Any]], *, cost_action: str = "search",
                        cost_req: Optional[Dict[str, Any]] = None, label: Optional[str] = None) -> CallOutcome:
    """Run ``fn(adapter)`` for provider ``pname`` if every gate allows it."""
    started = time.perf_counter()
    entry: Dict[str, Any] = {"provider": pname, "op": op, **({"tier": label} if label else {})}

    def done(out: CallOutcome) -> CallOutcome:
        entry["status"] = str(out.status) if out.status is not None else ("ok" if out.ok else "error")
        entry["ms"] = int((time.perf_counter() - started) * 1000)
        if out.error:
            entry["error"] = out.error[:200]
        trace.add(entry)
        out.entry = entry
        return out

    adp = ctx.registry.get(pname)
    if adp is None:
        return done(CallOutcome(False, status=503, error="provider_not_registered"))
    if not (ctx.catalog.get_providers().get(pname, {}) or {}).get("enabled", True):
        return done(CallOutcome(False, status=503, error="provider_disabled"))
    try:
        await asyncio.to_thread(ctx.quotas.check, pname, client_id, request_id)
    except ProviderQuotaExceeded as exc:
        return done(CallOutcome(False, status=429, error="provider_quota_exhausted", retry_after=exc.retry_after))
    if not ctx.breaker.allow(pname):
        return done(CallOutcome(False, status=503, error="circuit_open"))
    ok, retry_after, _ = ctx.limiter.check(client_id, pname)
    if not ok:
        return done(CallOutcome(False, status=429, error="rate_limited",
                                retry_after=int(retry_after + 0.5) if retry_after is not None else None))
    try:
        value = await fn(adp)
    except ProviderQuotaExceeded as exc:  # reserved inside the adapter's upstream attempt
        return done(CallOutcome(False, status=429, error="provider_quota_exhausted", retry_after=exc.retry_after))
    except Exception as e:
        status = getattr(e, "status_code", None) or 500
        # A 400/404/422 is about this request (a page missing from Keenable's index, a malformed query); it must
        # not open the provider's circuit for every other caller. Auth, credit and server errors do, unless the
        # adapter knows the error is about the page (``request_level``: Keenable could not read a blocked or
        # unreachable site, whatever the status).
        if int(status) not in REQUEST_LEVEL_STATUSES and not getattr(e, "request_level", False):
            ctx.breaker.record_failure(pname)
        return done(CallOutcome(False, status=int(status), error=f"{type(e).__name__}: {str(e)[:200]}"))
    ctx.breaker.record_success(pname)
    try:
        unit, units, usd = estimate_cost(ctx.catalog, pname, cost_action, cost_req or {})
        trace.usd += usd
        trace.units[pname] = trace.units.get(pname, 0.0) + units
        if usd:
            entry["usd"] = round(usd, 6)
    except Exception:
        pass
    return done(CallOutcome(True, value=value, status=200))


def enabled(ctx: V2Context, pname: str) -> bool:
    return ctx.registry.get(pname) is not None and bool(
        (ctx.catalog.get_providers().get(pname, {}) or {}).get("enabled", True))
