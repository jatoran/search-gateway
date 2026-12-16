"""Request context and the common pre-upstream reservation boundary."""

import asyncio
import time
from contextvars import ContextVar
from dataclasses import dataclass, field

@dataclass
class QuotaContext:
    quotas: object
    client_id: str
    request_id: str
    project_id: str | None = None
    costs: dict = field(default_factory=dict)


quota_context = ContextVar("provider_quota_context", default=None)


async def upstream_call(provider, call, *args, **kwargs):
    """Reserve before each HTTP/render attempt, including retries and failures."""
    ctx = quota_context.get()
    windows = await asyncio.to_thread(ctx.quotas.reserve, provider, ctx.client_id, ctx.request_id) if ctx else []
    started = time.perf_counter()
    status = 500
    try:
        result = await call(*args, **kwargs)
        status = getattr(result, "status_code", 200)
        return result
    finally:
        if ctx and provider == "google_cse":
            from gateway.storage.storage import record_usage
            from gateway.util.cost import estimate_cost
            daily_used = next(w["used"] for w in windows if w["period"] == "daily")
            unit, value, usd = estimate_cost(ctx.quotas.catalog, provider, "search", {}, daily_used=daily_used)
            ctx.costs[provider] = ctx.costs.get(provider, 0.0) + usd
            # Record every billable attempt, even when fallback or cancellation means
            # the final API response is attributed to another provider.
            record_usage({"request_id": ctx.request_id, "client_id": ctx.client_id,
                          "project_id": ctx.project_id, "provider": provider, "action": "search",
                          "response_meta": {"upstream_attempt": True, "daily_used": daily_used},
                          "units_used": value, "usd_estimate": usd,
                          "latency_ms": int((time.perf_counter() - started) * 1000),
                          "http_status": status, "error_code": None if status < 400 else "upstream_error"})
