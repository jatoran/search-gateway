"""Asynchronous client for the search gateway's v2 API (same behavior as ``SearchGateway``)."""
from __future__ import annotations

import asyncio
import time
from typing import Any, AsyncIterator, Dict, Iterable, List, Optional, Union
from urllib.parse import quote

import httpx

from ._core import (JOB_FINAL, Config, chunks, decide, decide_transport, encode, job_body, job_response, job_wait_s,
                    log_attempt, merge_pipeline, new_idempotency_key, payload_for)
from .errors import GatewayError, JobTimeout
from .types import (DiscoverResponse, ExtractResponse, JobItem, JobView, MonitorResponse, SearchResponse, Snapshot,
                    SnapshotMeta)


class AsyncSearchGateway:
    """One client per app and event loop. See ``SearchGateway`` for settings, retries, idempotency and jobs."""

    def __init__(self, client_id: Optional[str] = None, *, base_url: Optional[str] = None, api_key: Optional[str] = None,
                 hmac_secret: Optional[str] = None, project_id: Optional[str] = None, purpose: Optional[str] = None,
                 max_age_s: Optional[int] = None, defaults: Optional[Dict[str, Dict[str, Any]]] = None,
                 timeout_s: float = 300.0, max_retries: int = 3, max_retry_wait_s: float = 60.0,
                 max_concurrency: int = 4, job_threshold: int = 100, job_timeout_s: Optional[float] = None,
                 provider_api_key: Optional[str] = None, http: Optional[httpx.AsyncClient] = None):
        self.config = Config.build(client_id, base_url=base_url, api_key=api_key, hmac_secret=hmac_secret,
                                   project_id=project_id, purpose=purpose, max_age_s=max_age_s, defaults=defaults,
                                   timeout_s=timeout_s, max_retries=max_retries, max_retry_wait_s=max_retry_wait_s,
                                   max_concurrency=max_concurrency, job_threshold=job_threshold,
                                   job_timeout_s=job_timeout_s, provider_api_key=provider_api_key)
        self._http = http or httpx.AsyncClient(base_url=self.config.base_url, timeout=self.config.timeout_s)
        self._owns_http = http is None
        self._slots = asyncio.Semaphore(self.config.max_concurrency)

    async def aclose(self) -> None:
        if self._owns_http:
            await self._http.aclose()

    async def __aenter__(self) -> "AsyncSearchGateway":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.aclose()

    async def search(self, query: str, **params: Any) -> SearchResponse:
        return await self.request("POST", "/v2/search", payload_for(self.config, "search", {"query": query, **params}))

    async def extract(self, urls: Union[str, Iterable[str]], **params: Any) -> ExtractResponse:
        return await self._pipeline("extract", urls, params)

    async def monitor(self, urls: Union[str, Iterable[str]], **params: Any) -> MonitorResponse:
        return await self._pipeline("monitor", urls, params)

    async def discover(self, url: str, **params: Any) -> DiscoverResponse:
        return await self.request("POST", "/v2/discover", payload_for(self.config, "discover", {"url": url, **params}))

    async def resolve(self, urls: Union[str, Iterable[str]], **params: Any) -> Dict[str, Any]:
        url_list = [urls] if isinstance(urls, str) else list(urls)
        return await self.request("POST", "/v2/resolve", {"urls": url_list, **params})

    async def streams(self) -> Dict[str, Any]:
        return await self.request("GET", "/v2/streams", None)

    async def delete_stream(self, name: str) -> Dict[str, Any]:
        return await self.request("DELETE", f"/v2/streams/{quote(name, safe='')}", None)

    async def health(self) -> Dict[str, Any]:
        return await self.request("GET", "/v2/health", None)

    # ------------------------------------------------------------------ background jobs

    async def submit_job(self, endpoint: str, urls: Optional[Iterable[str]] = None, *,
                         requests: Optional[Iterable[Dict[str, Any]]] = None, label: Optional[str] = None,
                         **params: Any) -> JobView:
        body = job_body(self.config, endpoint, list(urls) if urls is not None else None,
                        list(requests) if requests is not None else None, label, params)
        return (await self.request("POST", "/v2/jobs", body))["job"]

    async def job(self, job_id: str, *, wait_s: float = 0) -> JobView:
        return (await self.request("GET", f"/v2/jobs/{quote(job_id, safe='')}?wait_s={wait_s:g}", None))["job"]

    async def wait_job(self, job_id: str, *, timeout_s: Optional[float] = None) -> JobView:
        deadline = None if timeout_s is None else time.monotonic() + timeout_s
        while True:
            view = await self.job(job_id, wait_s=job_wait_s(self.config, deadline))
            if view["status"] in JOB_FINAL:
                return view
            if deadline is not None and time.monotonic() >= deadline:
                raise JobTimeout(f"job {job_id} still {view['status']} after {timeout_s:g} s", job_id=job_id)

    async def job_results(self, job_id: str, *, page_size: int = 100) -> AsyncIterator[JobItem]:
        offset: Optional[int] = 0
        while offset is not None:
            page = await self.request("GET", f"/v2/jobs/{quote(job_id, safe='')}/results?offset={offset}&limit={page_size}",
                                      None)
            for item in page["items"]:
                yield item
            offset = page.get("next_offset")

    async def cancel_job(self, job_id: str) -> JobView:
        return (await self.request("POST", f"/v2/jobs/{quote(job_id, safe='')}/cancel", None))["job"]

    async def delete_job(self, job_id: str) -> Dict[str, Any]:
        return await self.request("DELETE", f"/v2/jobs/{quote(job_id, safe='')}", None)

    async def jobs(self, *, status: Optional[str] = None, limit: int = 50) -> List[JobView]:
        query = f"?limit={limit}" + (f"&status={status}" if status else "")
        return (await self.request("GET", f"/v2/jobs{query}", None))["jobs"]

    # ------------------------------------------------------------------ snapshots

    async def snapshots(self, url: Optional[str] = None, *, limit: int = 50) -> List[SnapshotMeta]:
        query = f"?limit={limit}" + (f"&url={quote(url, safe='')}" if url else "")
        return (await self.request("GET", f"/v2/snapshots{query}", None))["snapshots"]

    async def snapshot(self, snapshot_id: str, *, format: str = "markdown", mode: str = "full") -> Snapshot:
        path = f"/v2/snapshots/{quote(snapshot_id, safe='')}?format={format}&mode={mode}"
        return (await self.request("GET", path, None))["snapshot"]

    async def snapshot_diff(self, snapshot_id: str, *, against: Optional[str] = None,
                            mode: str = "full") -> Dict[str, Any]:
        query = f"?mode={mode}" + (f"&against={quote(against, safe='')}" if against else "")
        return await self.request("GET", f"/v2/snapshots/{quote(snapshot_id, safe='')}/diff{query}", None)

    async def delete_snapshot(self, snapshot_id: str) -> Dict[str, Any]:
        return await self.request("DELETE", f"/v2/snapshots/{quote(snapshot_id, safe='')}", None)

    # ------------------------------------------------------------------ plumbing

    async def _pipeline(self, endpoint: str, urls: Union[str, Iterable[str]], params: Dict[str, Any]) -> Any:
        url_list = [urls] if isinstance(urls, str) else list(urls)
        if not url_list:
            raise ValueError("at least one URL is required")
        if self.config.use_job(len(url_list)):
            return await self._via_job(endpoint, url_list, params)
        base = payload_for(self.config, endpoint, params)
        path = f"/v2/{endpoint}"
        responses = await asyncio.gather(*(self.request("POST", path, {**base, "urls": part}) for part in chunks(url_list)))
        return merge_pipeline(list(responses))

    async def _via_job(self, endpoint: str, urls: List[str], params: Dict[str, Any]) -> Any:
        job = await self.submit_job(endpoint, urls, **params)
        view = await self.wait_job(job["id"], timeout_s=self.config.job_timeout_s)
        slots = [slot async for slot in self.job_results(job["id"])]
        try:
            await self.delete_job(job["id"])
        except GatewayError:
            pass
        return job_response(endpoint, view, slots)

    async def request(self, method: str, path: str, payload: Optional[Dict[str, Any]], *,
                      idempotency_key: Optional[str] = None) -> Any:
        key = idempotency_key or (new_idempotency_key() if method.upper() == "POST" else None)
        headers, body = encode(self.config, method, payload, key)
        attempt = 0
        while True:
            started = time.monotonic()
            status, request_id = None, None
            async with self._slots:
                try:
                    resp = await self._http.request(method, self.config.base_url + path, content=body or None,
                                                    headers=headers)
                except httpx.TransportError as e:
                    outcome = decide_transport(e, attempt, self.config)
                else:
                    status, request_id = resp.status_code, resp.headers.get("X-Request-Id")
                    outcome = decide(resp, attempt, self.config)
            log_attempt(method, path, attempt, outcome, int((time.monotonic() - started) * 1000), status, request_id)
            if outcome.kind == "ok":
                return outcome.data
            if outcome.kind == "raise":
                raise outcome.error  # type: ignore[misc]
            await asyncio.sleep(outcome.delay_s)
            attempt += 1
