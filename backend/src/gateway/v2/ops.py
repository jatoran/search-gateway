"""The v2 operations behind the HTTP endpoints, runnable without an HTTP request.

``/v2/search``, ``/v2/extract``, ``/v2/monitor`` and ``/v2/discover`` call these after authentication, idempotency
and the budget check; background jobs (``jobs.py``) call them for each batch. Either way an operation builds the same
response body, writes the same log record, metrics and usage row, and spends through the same provider gates, so a
job's batch is billed and traced exactly like the request it replaces.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, List, Optional, Tuple

from gateway.adapters.base import set_proxy_override
from gateway.metrics.metrics import COST_USD, DUR, REQS, V2_ITEMS, V2_LLM_USD
from gateway.storage.storage import record_usage
from gateway.util.quota import QuotaContext, quota_context
from gateway.v2 import documents, jobs, streams
from gateway.v2.content import analyze_html, article_output, full_output
from gateway.v2.discover import run_discover
from gateway.v2.extract import ExtractOpts, Pipeline, markdown_to_text
from gateway.v2.llm import LLMLedger, key_label, llm_client, llm_ledger, llm_provider_key
from gateway.v2.models import (JOB_REQUEST_MODELS, V2DiscoverRequest, V2ExtractRequest, V2MonitorRequest,
                               V2SearchRequest)
from gateway.v2.monitor import run_monitor
from gateway.v2.providers import CallTrace, V2Context
from gateway.v2.search import InvalidProviders, SearchRejected, run_search
from gateway.v2.settings import client_settings, get_settings

logger = logging.getLogger("gateway.v2")


@dataclass
class OpResult:
    status: int
    body: Dict[str, Any]
    headers: Dict[str, str] = field(default_factory=dict)


@contextmanager
def provider_key_scope(key: Optional[str]) -> Iterator[None]:
    """The caller's own provider key for every model call made inside: an HTTP request's ``X-Provider-Api-Key``, or
    the key a job's caller submitted it with."""
    token = llm_provider_key.set(key or None)
    try:
        yield
    finally:
        llm_provider_key.reset(token)


@contextmanager
def request_scope(use_proxy: Optional[bool], client_id: Optional[str] = None) -> Iterator[LLMLedger]:
    """Per-operation model ledger, the client its model calls are billed to, and the egress choice."""
    ledger = LLMLedger(billed_to=key_label(llm_provider_key.get()))
    token = llm_ledger.set(ledger)
    client_token = llm_client.set(client_id)
    set_proxy_override(use_proxy)
    try:
        yield ledger
    finally:
        llm_ledger.reset(token)
        llm_client.reset(client_token)
        set_proxy_override(None)


def cost_of(trace: CallTrace, ledger: LLMLedger) -> Dict[str, Any]:
    cost = {"usd": round(trace.usd + ledger.usd, 6), "provider_usd": round(trace.usd, 6), "llm_usd": round(ledger.usd, 6),
            "llm_calls": ledger.calls, "provider_units": trace.units}
    if ledger.calls:
        cost["llm_billed_to"] = ledger.billed_to
    return cost


def record(action: str, provider: str, request_id: str, client_id: str, project_id: Optional[str], req: Dict[str, Any],
           meta: Dict[str, Any], usd: float, ms: int, status: int, error_code: Optional[str], ledger: LLMLedger) -> None:
    """Metrics and the usage row for one operation (``quota_summary``: per-attempt quota counters stay authoritative)."""
    for purpose, usd_p in ledger.by_purpose.items():
        if usd_p:
            V2_LLM_USD.labels(purpose=purpose).inc(usd_p)
    REQS.labels(provider=provider, action=action, client_id=client_id, status=str(status)).inc()
    COST_USD.labels(provider=provider, action=action, client_id=client_id).inc(usd)
    DUR.labels(provider=provider, action=action).observe(ms / 1000.0)
    record_usage({"request_id": request_id, "client_id": client_id, "project_id": project_id, "provider": provider,
                  "action": action, "request_json": req, "response_meta": {**meta, "api_version": "v2", "quota_summary": True},
                  "units_used": 0, "usd_estimate": usd, "latency_ms": ms, "http_status": status, "error_code": error_code})


def _job_meta(job_id: Optional[str]) -> Dict[str, Any]:
    return {"job_id": job_id} if job_id else {}


# ------------------------------------------------------------------ search

async def search(ctx: V2Context, client_id: str, project_id: Optional[str], req: V2SearchRequest, request_id: str,
                 *, job_id: Optional[str] = None) -> OpResult:
    """``/v2/search``. Raises ``search.InvalidProviders`` for an explicit chain naming unknown providers."""
    payload = req.model_dump()
    headers = {"X-Request-Id": request_id, "X-Api-Version": "v2"}
    client = client_settings(ctx.overrides, client_id)
    started = time.perf_counter()
    with request_scope(req.use_proxy, client_id) as ledger:
        try:
            out = await run_search(ctx, req, client_id, request_id, client)
        except SearchRejected as e:
            ms = int((time.perf_counter() - started) * 1000)
            body = {"success": False, "request_id": request_id, "api_version": "v2", "query": req.query,
                    "error": {"code": "unanswerable_query",
                              "message": "the query depends on context it does not contain; add the missing subject "
                                         "(for example the organization or project name) or pass force=true",
                              "route": e.route},
                    "cost": cost_of(CallTrace(), ledger), "latency_ms": ms}
            record("v2:search", "router", request_id, client_id, project_id, payload,
                   {"route": e.route, "rejected": True, **_job_meta(job_id)}, ledger.usd, ms, 422, "unanswerable_query",
                   ledger)
            return OpResult(422, body, headers)
    stream_view = None
    if req.stream and out.any_ok:
        out.results, stream_view = streams.annotate(client_id, req.stream, out.results, req.since, req.only_new)
        for n, r in enumerate(out.results, 1):
            r["rank"] = n
    ms = int((time.perf_counter() - started) * 1000)
    cost = cost_of(out.trace, ledger)
    provider = out.provider or (out.trace.entries[-1]["provider"] if out.trace.entries else "none")
    body: Dict[str, Any] = {
        "success": out.any_ok, "request_id": request_id, "api_version": "v2", "client_id": client_id,
        "query": req.query, "kind": out.route.kind, "route": out.route.as_dict(), "provider": out.provider,
        "fallback": out.fallback, "results": out.results, "count": len(out.results), "routing": out.trace.entries,
        "cost": cost, "latency_ms": ms,
    }
    if out.merged:
        body["merged"] = out.merged
    if stream_view:
        body["stream"] = stream_view
    if out.warnings:
        body["warnings"] = out.warnings
    status, error_code = 200, None
    if not out.any_ok:
        all_quota = out.trace.entries and all(e.get("status") == "429" for e in out.trace.entries)
        status = 429 if all_quota else 502
        error_code = "providers_rate_limited" if all_quota else "all_providers_failed"
        body["error"] = {"code": error_code, "message": "no provider in the chain answered",
                         "providers": [{k: e.get(k) for k in ("provider", "status", "error")} for e in out.trace.entries]}
        if all_quota and out.retry_after:
            headers["Retry-After"] = str(out.retry_after)
    logger.info("v2 search", extra={"extra_fields": {
        "component": "v2_search", "request_id": request_id, "client_id": client_id, "kind": out.route.kind,
        "route_source": out.route.source, "intent": out.route.intent, "provider": out.provider, "fallback": out.fallback,
        "merged": out.merged, "results": len(out.results), "status": status, "ms": ms, "usd": cost["usd"], "llm_billed_to": ledger.billed_to,
        **_job_meta(job_id),
        "chain": [f"{e['provider']}:{e.get('status')}" for e in out.trace.entries]}})
    record("v2:search", provider, request_id, client_id, project_id, payload,
           {"items_count": len(out.results), "route": out.route.as_dict(), "fallback": out.fallback, **_job_meta(job_id),
            **({"merged": out.merged} if out.merged else {}),
            "chain": [{k: e.get(k) for k in ("provider", "status", "results", "tier")} for e in out.trace.entries]},
           cost["usd"], ms, status, error_code, ledger)
    return OpResult(status, body, headers)


# ------------------------------------------------------------------ extract and monitor

def extract_opts(req: V2ExtractRequest) -> ExtractOpts:
    return ExtractOpts(mode=req.mode, format=req.format, render=req.render, max_age_s=req.max_age_s, gate=req.gate,
                       paid_fallback=req.paid_fallback, max_chars=req.max_chars, purpose=req.purpose, ocr=req.ocr,
                       respect_robots=req.respect_robots, use_proxy=req.use_proxy,
                       follow_attachments=req.follow_attachments, attachment_match=req.attachment_match,
                       schema=req.schema_, instructions=req.instructions, schema_model=req.schema_model,
                       field_evidence=req.field_evidence, archive=req.archive, archive_days=req.archive_days)


def monitor_opts(req: V2MonitorRequest) -> ExtractOpts:
    return ExtractOpts(mode="full" if req.mode == "full" else "auto", format=req.format, render=req.render,
                       max_age_s=req.max_age_s,
                       paid_fallback=req.paid_fallback, use_proxy=req.use_proxy, schema=req.schema_,
                       instructions=req.instructions, schema_model=req.schema_model,
                       field_evidence=req.field_evidence, archive=req.archive, archive_days=req.archive_days)


async def pipeline(ctx: V2Context, action: str, client_id: str, project_id: Optional[str], req: Any, request_id: str,
                   *, job_id: Optional[str] = None) -> OpResult:
    """``/v2/extract`` (``action`` ``v2:extract``) or ``/v2/monitor`` (``v2:monitor``); items in the order of
    ``req.urls``."""
    monitor = action == "v2:monitor"
    opts = monitor_opts(req) if monitor else extract_opts(req)
    payload = req.model_dump()
    client = client_settings(ctx.overrides, client_id)
    trace = CallTrace()
    started = time.perf_counter()
    with request_scope(req.use_proxy, client_id) as ledger:
        pipe = Pipeline(ctx, client_id, request_id, client, trace)
        if monitor:
            items = await run_monitor(pipe, req.urls, opts, include_content=req.include_content)
        else:
            _, items = await pipe.extract_many(req.urls, opts, include_content=True)
    ms = int((time.perf_counter() - started) * 1000)
    cost = cost_of(trace, ledger)
    key = "state" if monitor else "status"
    summary: Dict[str, Any] = dict(Counter(it.get(key) for it in items))
    if monitor:
        summary["changes"] = dict(Counter(it.get("change") for it in items))
        reread = sum(1 for it in items if it.get("fields_version_changed"))
        if reread:
            summary["changed_with_new_fields_version"] = reread
    summary["cache_hits"] = sum(1 for it in items if (it.get("cache") or {}).get("hit"))
    summary["revalidated"] = sum(1 for it in items if (it.get("cache") or {}).get("revalidated"))
    for it in items:
        c = it.get("cache") or {}
        V2_ITEMS.labels(action=action, status=str(it.get(key)), tier=str(it.get("tier")),
                        cache="revalidated" if c.get("revalidated") else ("hit" if c.get("hit") else "miss")).inc()
    body = {"success": True, "request_id": request_id, "api_version": "v2", "client_id": client_id,
            "items": items, "count": len(items), "summary": summary, "cost": cost, "latency_ms": ms}
    tiers = dict(Counter(str(it.get("tier")) for it in items))
    name = action.split(":")[1]
    logger.info(f"v2 {name}", extra={"extra_fields": {
        "component": "v2_" + name, "request_id": request_id, "client_id": client_id, "urls": len(req.urls),
        "summary": summary, "tiers": tiers, "ms": ms, "usd": cost["usd"], "llm_billed_to": ledger.billed_to,
        **_job_meta(job_id)}})
    record(action, "v2-pipeline", request_id, client_id, project_id, payload,
           {"items_count": len(items), "summary": summary, "tiers": tiers, "provider_calls": len(trace.entries),
            **_job_meta(job_id)}, cost["usd"], ms, 200, None, ledger)
    return OpResult(200, body, {"X-Request-Id": request_id, "X-Api-Version": "v2"})


# ------------------------------------------------------------------ discover

async def discover(ctx: V2Context, client_id: str, project_id: Optional[str], req: V2DiscoverRequest, request_id: str,
                   *, job_id: Optional[str] = None) -> OpResult:
    """``/v2/discover``."""
    payload = req.model_dump()
    client = client_settings(ctx.overrides, client_id)
    trace = CallTrace()
    started = time.perf_counter()
    with request_scope(req.use_proxy, client_id) as ledger:
        out = await run_discover(Pipeline(ctx, client_id, request_id, client, trace), req)
    stream_view = None
    if req.stream and out.items and not out.error:
        out.items, stream_view = streams.annotate(client_id, req.stream, out.items, req.since, req.only_new)
    ms = int((time.perf_counter() - started) * 1000)
    cost = cost_of(trace, ledger)
    status = 200 if not out.error else 422 if out.error.get("code") == "not_a_listing" else 502
    body: Dict[str, Any] = {
        "success": out.error is None, "request_id": request_id, "api_version": "v2", "client_id": client_id,
        "url": out.url, "final_url": out.final_url, "mode": out.mode, "items": out.items, "count": len(out.items),
        "sources": out.sources, "cost": cost, "latency_ms": ms}
    for key, value in (("stream", stream_view), ("google_news", out.google_news), ("warnings", out.warnings),
                       ("error", out.error)):
        if value:
            body[key] = value
    logger.info("v2 discover", extra={"extra_fields": {
        "component": "v2_discover", "request_id": request_id, "client_id": client_id, "mode": out.mode,
        "host": (out.final_url or out.url).split("/")[2] if "//" in (out.final_url or out.url) else "",
        "items": len(out.items), "fetches": out.fetches, "status": status, "ms": ms, "usd": cost["usd"],
        "llm_billed_to": ledger.billed_to,
        "sources": {k: (v.get("items") if isinstance(v, dict) else v) for k, v in out.sources.items()},
        **_job_meta(job_id), **({"error": out.error.get("code")} if out.error else {})}})
    record("v2:discover", "v2-pipeline", request_id, client_id, project_id, payload,
           {"items_count": len(out.items), "fetches": out.fetches, "mode": out.mode, **_job_meta(job_id),
            **({"stream": stream_view} if stream_view else {})},
           cost["usd"], ms, status, (out.error or {}).get("code"), ledger)
    return OpResult(status, body, {"X-Request-Id": request_id, "X-Api-Version": "v2"})


# ------------------------------------------------------------------ snapshots

async def snapshot_content(meta: Dict[str, Any], body: str, fmt: str, mode: str) -> str:
    """A snapshot rendered as the extract endpoint would have rendered that copy: ``raw`` is the stored body, HTML
    becomes the full page or the main article as Markdown or text, other kinds their stored text."""
    if fmt == "raw":
        return body
    kind = meta.get("kind")
    if kind == "html":
        a = await asyncio.to_thread(analyze_html, body, meta.get("final_url") or meta["url"], meta.get("fetched_at"))
        return article_output(a, fmt) if mode == "article" else full_output(a, fmt)
    if fmt == "text" and kind == "document":
        return documents.markdown_to_plain(body)
    if fmt == "text" and kind == "markdown":
        return markdown_to_text(body)
    return body


# ------------------------------------------------------------------ background job batches

def job_executor(ctx: V2Context) -> jobs.Executor:
    """Runs one job batch through the operations above, under the job's client and project for quotas and usage."""

    async def execute(job: Dict[str, Any], items: List[Tuple[int, Any, int]],
                      request_id: str) -> Tuple[List[jobs.ItemOutcome], float, Dict[str, Any]]:
        provider_key = jobs.provider_key_for(job["id"])
        if job.get("provider_key_label") and provider_key is None:
            # Submitted with the caller's key, which a restart has dropped: never fall back to the gateway's key.
            raise jobs.ProviderKeyUnavailable(job["id"])
        token = quota_context.set(QuotaContext(ctx.quotas, job["client_id"], request_id, job.get("project_id")))
        try:
            with provider_key_scope(provider_key):
                return await run_items(job, items, request_id)
        finally:
            quota_context.reset(token)

    async def run_items(job: Dict[str, Any], items: List[Tuple[int, Any, int]],
                        request_id: str) -> Tuple[List[jobs.ItemOutcome], float, Dict[str, Any]]:
        kind, params, client_id, project_id = job["kind"], job["params"], job["client_id"], job.get("project_id")
        if kind in ("extract", "monitor"):
            req = JOB_REQUEST_MODELS[kind].model_validate({**params, "urls": [inp for _, inp, _ in items]})
            res = await pipeline(ctx, f"v2:{kind}", client_id, project_id, req, request_id, job_id=job["id"])
            outcomes = [jobs.ItemOutcome(idx, "done", 200, item) for (idx, _, _), item in zip(items, res.body["items"])]
            return outcomes, float(res.body["cost"]["usd"]), res.body["summary"]
        (idx, inp, attempt), = items
        req = JOB_REQUEST_MODELS[kind].model_validate({**params, **inp})
        if kind == "search":
            try:
                res = await search(ctx, client_id, project_id, req, request_id, job_id=job["id"])
            except InvalidProviders as e:
                return [jobs.ItemOutcome(idx, "failed", 400, None, f"invalid_providers: {e}"[:300])], 0.0, {"failed": 1}
            retryable, count = res.status in (429, 502), {"results": len(res.body.get("results") or [])}
        else:
            res = await discover(ctx, client_id, project_id, req, request_id, job_id=job["id"])
            retryable, count = res.status == 502, {"items": len(res.body.get("items") or [])}
        usd = float((res.body.get("cost") or {}).get("usd") or 0.0)
        if res.status == 200:
            return [jobs.ItemOutcome(idx, "done", 200, res.body)], usd, {"ok": 1, **count}
        code = (res.body.get("error") or {}).get("code") or f"http_{res.status}"
        if retryable and attempt < get_settings().jobs_item_attempts:
            try:
                retry_after = int(float(res.headers.get("Retry-After") or 0))
            except ValueError:
                retry_after = 0
            wait = max(jobs.retry_delay(attempt), retry_after)
            return [jobs.ItemOutcome(idx, "retry", res.status, None, code, wait)], usd, {}
        return [jobs.ItemOutcome(idx, "failed", res.status, res.body, code)], usd, {"failed": 1}

    return execute
