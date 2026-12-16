"""HTTP surface of v2: search, extract, monitor, discover, resolve, seen streams, background jobs, health, and the
client library.

v1 endpoints are untouched; v2 shares their authentication, provider limits, quotas, circuit breakers, budgets,
idempotency store and usage log. The operations themselves live in ``ops.py`` so background jobs run the same code;
this module adds the HTTP framing: idempotent replays, the budget check, status codes and headers. Usage rows use
actions ``v2:<endpoint>`` and are marked ``quota_summary`` so the per-attempt quota counters stay authoritative.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import ValidationError

from gateway.security.auth import require_client
from gateway.storage.budgets import budget_remaining_usd
from gateway.util.quota import quota_context
from gateway.v2 import client_dist, fields, gnews, jobs, ops, snapshots, store, streams
from gateway.v2.content import words
from gateway.v2.fetcher import CURL_AVAILABLE, get_fetcher
from gateway.v2.llm import LLMLedger, get_llm, key_label
from gateway.v2.models import (JOB_REQUEST_MODELS, V2DiscoverRequest, V2ExtractRequest, V2JobRequest, V2MonitorRequest,
                               V2ResolveRequest, V2SearchRequest)
from gateway.v2.providers import V2Context
from gateway.v2.search import InvalidProviders
from gateway.v2.settings import client_settings, get_settings

logger = logging.getLogger("gateway.v2")


def _request_id() -> str:
    ctx = quota_context.get()
    if ctx is not None:
        return ctx.request_id
    import uuid
    return str(uuid.uuid4())


def _headers(request_id: str) -> Dict[str, str]:
    return {"X-Request-Id": request_id, "X-Api-Version": "v2"}


def _archive_response(version: str, data: bytes) -> Response:
    return Response(data, media_type="application/gzip", headers={
        "Content-Disposition": f'attachment; filename="{client_dist.NAME}-{version}.tar.gz"',
        "X-Client-Version": version, "Cache-Control": "no-cache"})


def provider_key(x_provider_api_key: Optional[str] = Header(None, alias="X-Provider-Api-Key")) -> Optional[str]:
    """The caller's own provider key for the model calls its request causes (``llm.llm_provider_key``)."""
    key = (x_provider_api_key or "").strip()
    if not key:
        return None
    if len(key) > 512 or any(not (32 < ord(c) < 127) for c in key):
        raise HTTPException(status_code=400, detail={"code": "invalid_provider_key",
                                                     "message": "X-Provider-Api-Key must be one printable token"})
    return key


def _budget_guard(ctx: V2Context, client_id: str) -> None:
    rem, reset_at = budget_remaining_usd(ctx.overrides, client_id)
    if rem is not None and rem <= 0:
        raise HTTPException(status_code=429, detail="budget_exceeded", headers={"X-Budget-Reset-At": reset_at or ""})


def _job_params(req: V2JobRequest) -> Dict[str, Any]:
    """Validate a job's options against the endpoint's own request model, so a bad option fails at submission rather
    than in every batch. Extract and monitor keep the options the caller set (the gateway's defaults apply at run
    time); search and discover requests are each checked with the defaults merged under them."""
    model = JOB_REQUEST_MODELS[req.kind]
    index = None
    try:
        if req.kind in ("extract", "monitor"):
            checked = model.model_validate({**req.params, "urls": req.urls[:1]})
            return checked.model_dump(by_alias=True, exclude={"urls"}, exclude_unset=True)
        for index, one in enumerate(req.requests or []):
            if not isinstance(one, dict):
                raise ValueError("each request must be an object")
            model.model_validate({**req.params, **one})
        return dict(req.params)
    except (ValidationError, ValueError) as e:
        detail: Dict[str, Any] = {"code": "invalid_job_request", "message": str(e)[:1000]}
        if index is not None:
            detail["index"] = index
        raise HTTPException(status_code=422, detail=detail)


def register_v2(app: FastAPI, ctx: V2Context) -> None:
    tags = ["v2"]
    runner = jobs.JobRunner(execute=ops.job_executor(ctx), budget=lambda cid: budget_remaining_usd(ctx.overrides, cid),
                            maintenance=[snapshots.maintain])
    app.state.v2_jobs = runner

    async def _start_jobs() -> None:
        runner.start()

    async def _stop_jobs() -> None:
        await runner.stop()

    app.add_event_handler("startup", _start_jobs)
    app.add_event_handler("shutdown", _stop_jobs)

    async def _call(request: Request, client_id: str, idempotency_key: Optional[str], payload: Dict[str, Any],
                    run: Callable[[str], Awaitable[ops.OpResult]], key: Optional[str] = None) -> JSONResponse:
        """Idempotent replay, budget check, the operation (its model calls billed to the caller's key when it sent
        one), and the replay record for a successful answer."""
        request_id = _request_id()
        prior = await ctx.maybe_idempotent(client_id, request, idempotency_key, payload)
        if prior is not None:
            return JSONResponse({**prior, "idempotent_replay": True}, headers=_headers(request_id))
        _budget_guard(ctx, client_id)
        with ops.provider_key_scope(key):
            res = await run(request_id)
        if res.status == 200:
            await ctx.save_idempotency(client_id, request, idempotency_key, res.body)
        return JSONResponse(res.body, status_code=res.status, headers=res.headers)

    @app.post("/v2/search", tags=tags, summary="Search (v2: Keenable first, intent routing, capped Brave fallback)")
    async def v2_search(req: V2SearchRequest, request: Request, x_client_id: str = Depends(require_client),
                        x_project_id: Optional[str] = Header(None, alias="X-Project-Id"),
                        idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
                        key: Optional[str] = Depends(provider_key)):
        async def run(request_id: str) -> ops.OpResult:
            try:
                return await ops.search(ctx, x_client_id, x_project_id, req, request_id)
            except InvalidProviders as e:
                raise HTTPException(status_code=400, detail={"code": "invalid_providers", "message": str(e)})
        return await _call(request, x_client_id, idempotency_key, req.model_dump(), run, key)

    @app.post("/v2/extract", tags=tags, summary="Extract (v2: cached static fetch, Keenable/browser tiers, page-state gate)")
    async def v2_extract(req: V2ExtractRequest, request: Request, x_client_id: str = Depends(require_client),
                         x_project_id: Optional[str] = Header(None, alias="X-Project-Id"),
                         idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
                         key: Optional[str] = Depends(provider_key)):
        return await _call(request, x_client_id, idempotency_key, req.model_dump(),
                           lambda rid: ops.pipeline(ctx, "v2:extract", x_client_id, x_project_id, req, rid), key)

    @app.post("/v2/monitor", tags=tags, summary="Monitor pages for changes (v2: field fingerprints, gone on 404)")
    async def v2_monitor(req: V2MonitorRequest, request: Request, x_client_id: str = Depends(require_client),
                         x_project_id: Optional[str] = Header(None, alias="X-Project-Id"),
                         idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
                         key: Optional[str] = Depends(provider_key)):
        return await _call(request, x_client_id, idempotency_key, req.model_dump(),
                           lambda rid: ops.pipeline(ctx, "v2:monitor", x_client_id, x_project_id, req, rid), key)

    @app.post("/v2/discover", tags=tags, summary="Discover (v2: items a listing, feed or sitemap lists; or a site's URLs)")
    async def v2_discover(req: V2DiscoverRequest, request: Request, x_client_id: str = Depends(require_client),
                          x_project_id: Optional[str] = Header(None, alias="X-Project-Id"),
                          idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
                          key: Optional[str] = Depends(provider_key)):
        return await _call(request, x_client_id, idempotency_key, req.model_dump(),
                           lambda rid: ops.discover(ctx, x_client_id, x_project_id, req, rid), key)

    @app.post("/v2/resolve", tags=tags, summary="Resolve links: Google News article ids to publisher URLs, redirects to "
                                                "their targets")
    async def v2_resolve(req: V2ResolveRequest, x_client_id: str = Depends(require_client),
                         x_project_id: Optional[str] = Header(None, alias="X-Project-Id")):
        request_id = _request_id()
        started = time.perf_counter()
        gn = [u for u in req.urls if gnews.is_google_news(u)]
        other = [u for u in req.urls if not gnews.is_google_news(u)]
        if len(other) > 20:
            raise HTTPException(status_code=400, detail={"code": "too_many_redirect_urls",
                                                         "message": "at most 20 non-Google-News URLs per call"})
        decoded = await gnews.decode(gn, max_new=50) if gn else None
        fetcher = get_fetcher()
        followed = await asyncio.gather(*(fetcher.fetch(u, timeout_s=15, use_proxy=bool(req.use_proxy)) for u in other))
        by_url = dict(zip(other, followed))
        items = []
        for u in req.urls:
            if u in by_url:
                fr = by_url[u]
                items.append({"url": u, "resolved_url": fr.final_url if not fr.error else None, "method": "redirect",
                              "http_status": fr.status, **({"error": fr.error[:200]} if fr.error else {})})
            else:
                real = decoded.urls.get(u) if decoded else None
                error = (decoded.errors.get(u) if decoded else None) or "deferred"
                items.append({"url": u, "resolved_url": real, "method": "google_news",
                              **({} if real else {"error": error}),
                              **({"failure": decoded.failure[u]} if not real and decoded and u in decoded.failure else {})})
        ms = int((time.perf_counter() - started) * 1000)
        body = {"success": True, "request_id": request_id, "api_version": "v2", "items": items, "count": len(items),
                "latency_ms": ms}
        if decoded is not None:
            body["google_news"] = {"decoded": decoded.decoded, "from_cache": decoded.from_cache, "failed": decoded.failed,
                                   "skipped": decoded.skipped, "budget": decoded.budget}
        ops.record("v2:resolve", "v2-pipeline", request_id, x_client_id, x_project_id, req.model_dump(),
                   {"items_count": len(items), "google_news": len(gn)}, 0.0, ms, 200, None, LLMLedger())
        return JSONResponse(body, headers=_headers(request_id))

    @app.get("/v2/streams", tags=tags, summary="This client's seen streams")
    async def v2_streams(x_client_id: str = Depends(require_client)):
        return {"streams": streams.list_streams(x_client_id),
                "retention": {"idle_days": get_settings().stream_idle_days, "item_days": get_settings().stream_item_days}}

    @app.delete("/v2/streams/{name:path}", tags=tags, summary="Forget a seen stream (every item becomes new again)")
    async def v2_stream_delete(name: str, x_client_id: str = Depends(require_client)):
        n = streams.delete_stream(x_client_id, name)
        if n < 0:
            raise HTTPException(status_code=404, detail={"code": "stream_not_found", "message": name})
        return {"deleted": name, "items": n}

    # ------------------------------------------------------------------ background jobs (jobs.py)

    def _job_or_404(client_id: str, job_id: str) -> Dict[str, Any]:
        view = jobs.get(client_id, job_id)
        if view is None:
            raise HTTPException(status_code=404, detail={"code": "job_not_found", "message": job_id})
        return view

    @app.post("/v2/jobs", tags=tags, status_code=202,
              summary="Submit a background job: many URLs to extract or monitor, or many searches or discoveries")
    async def v2_job_submit(req: V2JobRequest, request: Request, x_client_id: str = Depends(require_client),
                            x_project_id: Optional[str] = Header(None, alias="X-Project-Id"),
                            idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
                            key: Optional[str] = Depends(provider_key)):
        request_id = _request_id()
        started = time.perf_counter()
        payload = req.model_dump()
        prior = await ctx.maybe_idempotent(x_client_id, request, idempotency_key, payload)
        if prior is not None:
            _reattach(x_client_id, key)
            return JSONResponse({**prior, "idempotent_replay": True}, status_code=202, headers=_headers(request_id))
        _budget_guard(ctx, x_client_id)
        s = get_settings()
        inputs: List[Any] = list(req.urls if req.kind in ("extract", "monitor") else req.requests or [])
        if len(inputs) > s.jobs_max_items:
            raise HTTPException(status_code=422, detail={"code": "too_many_items",
                                                         "message": f"at most {s.jobs_max_items} items per job"})
        params = _job_params(req)
        if jobs.active_count(x_client_id) >= s.jobs_max_active:
            raise HTTPException(status_code=429, headers={"Retry-After": "60"}, detail={
                "code": "too_many_jobs", "message": f"at most {s.jobs_max_active} unfinished jobs per client"})
        if jobs.total_bytes() >= s.jobs_max_bytes:
            raise HTTPException(status_code=503, headers={"Retry-After": "600"}, detail={
                "code": "jobs_storage_full", "message": "stored job results are at V2_JOBS_MAX_BYTES; retry later"})
        job = jobs.create(x_client_id, x_project_id, req.kind, req.label, params, inputs, provider_key=key)
        runner.start()
        runner.wake()
        ms = int((time.perf_counter() - started) * 1000)
        logger.info("v2 job submitted", extra={"extra_fields": {
            "component": "v2_jobs", "request_id": request_id, "client_id": x_client_id, "job_id": job["id"],
            "kind": req.kind, "items": len(inputs), "label": req.label, "billed_to": key_label(key)}})
        ops.record("v2:jobs", "v2-jobs", request_id, x_client_id, x_project_id,
                   {"kind": req.kind, "items": len(inputs), "params": params, "label": req.label},
                   {"job_id": job["id"]}, 0.0, ms, 202, None, LLMLedger())
        body = {"success": True, "request_id": request_id, "api_version": "v2", "job": job}
        await ctx.save_idempotency(x_client_id, request, idempotency_key, body)
        return JSONResponse(body, status_code=202, headers=_headers(request_id))

    def _reattach(client_id: str, key: Optional[str]) -> None:
        """A jobs request carrying the caller's key gives it back to the caller's jobs submitted with it, so a job
        paused after a restart (``provider_key_unavailable``) resumes."""
        if key and jobs.attach_key(client_id, key):
            runner.wake()

    @app.get("/v2/jobs", tags=tags, summary="This client's jobs, newest first")
    async def v2_jobs_list(status: Optional[str] = Query(None, pattern="^(queued|running|paused|done|cancelled|failed)$"),
                           limit: int = Query(50, ge=1, le=200), x_client_id: str = Depends(require_client),
                           key: Optional[str] = Depends(provider_key)):
        _reattach(x_client_id, key)
        return {"jobs": jobs.list_jobs(x_client_id, status=status, limit=limit)}

    @app.get("/v2/jobs/{job_id}", tags=tags, summary="A job's status and progress; wait_s long-polls until it finishes")
    async def v2_job_get(job_id: str, wait_s: float = Query(0, ge=0, le=60), x_client_id: str = Depends(require_client),
                         key: Optional[str] = Depends(provider_key)):
        _reattach(x_client_id, key)
        deadline = time.monotonic() + wait_s
        while True:
            view = _job_or_404(x_client_id, job_id)
            left = deadline - time.monotonic()
            if view["status"] in jobs.FINAL or left <= 0:
                return {"job": view}
            await asyncio.sleep(min(0.5, left))

    @app.get("/v2/jobs/{job_id}/results", tags=tags, summary="A job's items in input order, finished or not")
    async def v2_job_results(job_id: str, offset: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=500),
                             x_client_id: str = Depends(require_client), key: Optional[str] = Depends(provider_key)):
        _reattach(x_client_id, key)
        items = jobs.results(x_client_id, job_id, offset, limit)
        if items is None:
            raise HTTPException(status_code=404, detail={"code": "job_not_found", "message": job_id})
        view = _job_or_404(x_client_id, job_id)
        end = offset + len(items)
        return {"job_id": job_id, "status": view["status"], "total": view["total"], "offset": offset,
                "next_offset": end if end < view["total"] else None, "items": items}

    @app.post("/v2/jobs/{job_id}/cancel", tags=tags, summary="Stop a job; finished items keep their results")
    async def v2_job_cancel(job_id: str, x_client_id: str = Depends(require_client)):
        view = jobs.cancel(x_client_id, job_id)
        if view is None:
            raise HTTPException(status_code=404, detail={"code": "job_not_found", "message": job_id})
        return {"job": view}

    @app.delete("/v2/jobs/{job_id}", tags=tags, summary="Cancel a job if it is running and delete it with its results")
    async def v2_job_delete(job_id: str, x_client_id: str = Depends(require_client)):
        last = jobs.delete(x_client_id, job_id)
        if last is None:
            raise HTTPException(status_code=404, detail={"code": "job_not_found", "message": job_id})
        return {"deleted": job_id, "status": last}

    # ------------------------------------------------------------------ snapshots (snapshots.py)

    def _snapshot_or_404(client_id: str, snapshot_id: str):
        got = snapshots.get(client_id, snapshot_id)
        if got is None:
            raise HTTPException(status_code=404, detail={"code": "snapshot_not_found", "message": snapshot_id})
        return got

    @app.get("/v2/snapshots", tags=tags, summary="This client's snapshots, newest first; url= gives one page's history")
    async def v2_snapshots_list(url: Optional[str] = Query(None, max_length=4000), limit: int = Query(50, ge=1, le=500),
                                x_client_id: str = Depends(require_client)):
        return {"snapshots": snapshots.list_snapshots(x_client_id, url, limit)}

    @app.get("/v2/snapshots/{snapshot_id}", tags=tags, summary="One snapshot with its content as it was archived")
    async def v2_snapshot_get(snapshot_id: str, format: str = Query("markdown", pattern="^(markdown|text|raw)$"),
                              mode: str = Query("full", pattern="^(full|article)$"),
                              x_client_id: str = Depends(require_client)):
        meta, body = _snapshot_or_404(x_client_id, snapshot_id)
        content = await ops.snapshot_content(meta, body, format, mode)
        rendered = {"format": format, **({"mode": mode} if meta.get("kind") == "html" and format != "raw" else {})}
        return {"snapshot": {**meta, **rendered, "words": words(content), "content": content}}

    @app.get("/v2/snapshots/{snapshot_id}/diff", tags=tags,
             summary="What changed between a snapshot and an earlier one (default: the previous snapshot of its page)")
    async def v2_snapshot_diff(snapshot_id: str, against: Optional[str] = Query(None, max_length=100),
                               mode: str = Query("full", pattern="^(full|article)$"),
                               x_client_id: str = Depends(require_client)):
        new_meta, new_body = _snapshot_or_404(x_client_id, snapshot_id)
        against = against or snapshots.previous_of(x_client_id, snapshot_id)
        if against is None:
            raise HTTPException(status_code=404, detail={"code": "no_previous_snapshot",
                                                         "message": "this is the first snapshot of its page"})
        old_meta, old_body = _snapshot_or_404(x_client_id, against)
        old_text, new_text = await asyncio.gather(ops.snapshot_content(old_meta, old_body, "text", mode),
                                                  ops.snapshot_content(new_meta, new_body, "text", mode))
        changes = snapshots.diff(old_text, new_text, f"{against} ({old_meta.get('fetched_at_iso')})",
                                 f"{snapshot_id} ({new_meta.get('fetched_at_iso')})")
        return {"from": old_meta, "to": new_meta, "mode": mode, **changes}

    @app.delete("/v2/snapshots/{snapshot_id}", tags=tags, summary="Delete a snapshot")
    async def v2_snapshot_delete(snapshot_id: str, x_client_id: str = Depends(require_client)):
        if not snapshots.delete(x_client_id, snapshot_id):
            raise HTTPException(status_code=404, detail={"code": "snapshot_not_found", "message": snapshot_id})
        return {"deleted": snapshot_id}

    # ------------------------------------------------------------------ library and health

    @app.get("/v2/client/python/search_gateway_client.tar.gz", tags=tags,
             summary="The current Python client library as an installable source archive: pip install <this URL>. "
                     "It moves with deploys; lock the versioned URL (X-Client-Version names the version)")
    async def v2_client_python():
        try:
            version, data = client_dist.current()
        except FileNotFoundError:
            raise HTTPException(status_code=404, detail="client library not bundled in this deployment")
        return _archive_response(version, data)

    @app.get("/v2/client/python/search_gateway_client-{version}.tar.gz", tags=tags,
             summary="One version of the Python client library, always the same bytes, so a lock's hash holds")
    async def v2_client_python_version(version: str):
        try:
            data = client_dist.archive(version) if client_dist.ARCHIVE_RE.match(
                f"{client_dist.NAME}-{version}.tar.gz") else None
            current = client_dist.current()[0]
        except FileNotFoundError:
            raise HTTPException(status_code=404, detail="client library not bundled in this deployment")
        if data is None:
            raise HTTPException(status_code=404, detail={
                "code": "client_version_not_found",
                "message": f"no client library {version} here; the current version is {current}",
                "versions": sorted(client_dist.releases(), key=lambda v: tuple(int(x) for x in v.split(".")))})
        return _archive_response(version, data)

    @app.get("/v2/health", tags=tags, summary="v2 component status and this client's v2 settings")
    async def v2_health(x_client_id: str = Depends(require_client), key: Optional[str] = Depends(provider_key)):
        s = get_settings()
        client = client_settings(ctx.overrides, x_client_id)
        keenable = ctx.registry.get("keenable")
        try:
            import trafilatura  # noqa: F401
            traf = True
        except Exception:
            traf = False
        try:
            import pymupdf  # noqa: F401
            pdf = True
        except Exception:
            pdf = False
        llm = get_llm()
        try:
            cache = store.cache_stats()
        except Exception as e:
            cache = {"error": repr(e)[:200]}
        try:
            library = client_dist.current()[0]
        except FileNotFoundError:
            library = None
        try:
            google_news = gnews.budget_state()
        except Exception as e:
            google_news = {"error": repr(e)[:200]}
        try:
            job_state: Dict[str, Any] = jobs.stats()
        except Exception as e:
            job_state = {"error": repr(e)[:200]}
        try:
            snapshot_state: Dict[str, Any] = snapshots.stats()
        except Exception as e:
            snapshot_state = {"error": repr(e)[:200]}
        return {
            "ok": CURL_AVAILABLE and traf and keenable is not None,
            "api_version": "v2",
            "components": {
                "static_fetch": CURL_AVAILABLE, "trafilatura": traf, "pdf": pdf,
                "keenable": bool(keenable is not None and keenable.config.api_key),
                "browser": bool(s.browser_enabled and ctx.registry.get("headless_playwright") is not None),
                "llm": {"enabled": s.llm_enabled, "available": llm.available(), "gateway": s.gg_url,
                        "project": f"{s.gg_project}:{x_client_id}",
                        "models": {"gate": s.gate_model, "router": s.router_model, "blocks": s.blocks_model,
                                   "ocr": s.ocr_model, "fields": s.fields_model, "rerank": s.rerank_model}},
            },
            "client_library": {"python": library,
                               "install": f"pip install <gateway>/v2/client/python/search_gateway_client-{library}.tar.gz"},
            "fields_version": fields.FIELDS_VERSION,
            "chains": {"web": s.web_chain, "news": s.news_chain, "academic": s.academic_chain,
                       "paid_extract": s.paid_extract_chain, "brave_fallback": s.brave_fallback,
                       "merge": {"web": s.web_merge, "news": s.news_merge, "academic": s.academic_merge}},
            "cache": {**cache, "default_max_age_s": s.default_cache_ttl_s, "retention_s": s.cache_retention_s},
            "google_news_decoding": google_news,
            "streams": {"idle_days": s.stream_idle_days, "item_days": s.stream_item_days},
            "jobs": {**job_state, "runner": runner.running(), "workers": s.jobs_workers,
                     "running_batches": len(runner.inflight), "max_items": s.jobs_max_items,
                     "max_bytes": s.jobs_max_bytes, "retention_s": s.jobs_retention_s},
            "snapshots": {**snapshot_state, "default_days": s.snapshot_default_days, "max_bytes": s.snapshots_max_bytes,
                          "min_free_bytes": s.snapshots_min_free_bytes},
            "client": {"id": x_client_id, "route_queries": client.route_queries,
                       "allow_paid_fallback": client.allow_paid_fallback, "purpose_configured": bool(client.purpose),
                       "model_billing": key_label(key)},
        }
