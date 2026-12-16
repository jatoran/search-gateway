"""Synchronous client for the search gateway's v2 API."""
from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, Iterable, Iterator, List, Optional, Union
from urllib.parse import quote

import httpx

from ._core import (JOB_FINAL, Config, chunks, decide, decide_transport, encode, job_body, job_response, job_wait_s,
                    log_attempt, merge_pipeline, new_idempotency_key, payload_for)
from .errors import GatewayError, JobTimeout
from .types import (DiscoverResponse, ExtractResponse, JobItem, JobView, MonitorResponse, SearchResponse, Snapshot,
                    SnapshotMeta)


class SearchGateway:
    """One client per app. It is safe to share between threads.

    App-level settings live here, in the app's own code: ``purpose`` (sharpens query routing and compact mode),
    ``max_age_s`` (how old a cached page the app accepts) and ``defaults`` (any other field per endpoint, for example
    ``{"extract": {"paid_fallback": False}}``). A parameter passed on a call overrides all of them.

    Calls retry 429, 502, 503, 504 and connection failures with backoff, honour ``Retry-After`` up to
    ``max_retry_wait_s``, and reuse one ``Idempotency-Key`` across a call's retries so a retried request is never
    billed twice. At most ``max_concurrency`` requests are in flight at once.

    ``extract`` and ``monitor`` with more than ``job_threshold`` URLs (100; 0 never) run as one gateway job: the
    gateway's workers do the fetching, fairly shared with other apps, and the call returns the same response shape
    once the job ends (waiting at most ``job_timeout_s``, then raising ``JobTimeout`` with the job id).

    ``provider_api_key`` (or ``SEARCH_GATEWAY_PROVIDER_API_KEY``) is the app's own OpenRouter key: every model call
    the gateway makes for the app's requests and jobs (fields, OCR, page checks, routing) is billed to it, and each
    response's ``cost.llm_billed_to`` says so. Without it they are billed to the gateway's key.
    """

    def __init__(self, client_id: Optional[str] = None, *, base_url: Optional[str] = None, api_key: Optional[str] = None,
                 hmac_secret: Optional[str] = None, project_id: Optional[str] = None, purpose: Optional[str] = None,
                 max_age_s: Optional[int] = None, defaults: Optional[Dict[str, Dict[str, Any]]] = None,
                 timeout_s: float = 300.0, max_retries: int = 3, max_retry_wait_s: float = 60.0,
                 max_concurrency: int = 4, job_threshold: int = 100, job_timeout_s: Optional[float] = None,
                 provider_api_key: Optional[str] = None, http: Optional[httpx.Client] = None):
        self.config = Config.build(client_id, base_url=base_url, api_key=api_key, hmac_secret=hmac_secret,
                                   project_id=project_id, purpose=purpose, max_age_s=max_age_s, defaults=defaults,
                                   timeout_s=timeout_s, max_retries=max_retries, max_retry_wait_s=max_retry_wait_s,
                                   max_concurrency=max_concurrency, job_threshold=job_threshold,
                                   job_timeout_s=job_timeout_s, provider_api_key=provider_api_key)
        self._http = http or httpx.Client(base_url=self.config.base_url, timeout=self.config.timeout_s)
        self._owns_http = http is None
        self._slots = threading.BoundedSemaphore(self.config.max_concurrency)

    # ------------------------------------------------------------------ lifecycle

    def close(self) -> None:
        if self._owns_http:
            self._http.close()

    def __enter__(self) -> "SearchGateway":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # ------------------------------------------------------------------ endpoints

    def search(self, query: str, **params: Any) -> SearchResponse:
        """``POST /v2/search``. Raises ``UnanswerableQuery`` when the router judges the query not self-contained."""
        return self.request("POST", "/v2/search", payload_for(self.config, "search", {"query": query, **params}))

    def extract(self, urls: Union[str, Iterable[str]], **params: Any) -> ExtractResponse:
        """``POST /v2/extract``. Any number of URLs: more than 20 are sent as concurrent requests, more than
        ``job_threshold`` as one gateway job, and the answers merged into one response in the caller's order."""
        return self._pipeline("extract", urls, params)

    def monitor(self, urls: Union[str, Iterable[str]], **params: Any) -> MonitorResponse:
        """``POST /v2/monitor``; URL handling as in ``extract``."""
        return self._pipeline("monitor", urls, params)

    def discover(self, url: str, **params: Any) -> DiscoverResponse:
        """``POST /v2/discover``: the items a listing page, feed or sitemap lists (``mode="items"``), or a site's
        URLs (``mode="map"``). Pass ``stream`` and ``since`` to get only what is new since the last processed call."""
        return self.request("POST", "/v2/discover", payload_for(self.config, "discover", {"url": url, **params}))

    def resolve(self, urls: Union[str, Iterable[str]], **params: Any) -> Dict[str, Any]:
        """``POST /v2/resolve``: Google News links to publisher URLs (shared daily budget), other links to where
        their redirects lead."""
        url_list = [urls] if isinstance(urls, str) else list(urls)
        return self.request("POST", "/v2/resolve", {"urls": url_list, **params})

    def streams(self) -> Dict[str, Any]:
        """``GET /v2/streams``: this client's seen streams."""
        return self.request("GET", "/v2/streams", None)

    def delete_stream(self, name: str) -> Dict[str, Any]:
        """``DELETE /v2/streams/{name}``: forget a stream, so every item is new again."""
        return self.request("DELETE", f"/v2/streams/{quote(name, safe='')}", None)

    def health(self) -> Dict[str, Any]:
        """``GET /v2/health``: component status, provider chains, cache and this client's settings."""
        return self.request("GET", "/v2/health", None)

    # ------------------------------------------------------------------ background jobs

    def submit_job(self, endpoint: str, urls: Optional[Iterable[str]] = None, *,
                   requests: Optional[Iterable[Dict[str, Any]]] = None, label: Optional[str] = None,
                   **params: Any) -> JobView:
        """``POST /v2/jobs``: run many URLs (``extract``, ``monitor``) or many requests (``search``, ``discover``) in
        the gateway's background workers. ``params`` are the endpoint's options for every item. Returns the job."""
        body = job_body(self.config, endpoint, list(urls) if urls is not None else None,
                        list(requests) if requests is not None else None, label, params)
        return self.request("POST", "/v2/jobs", body)["job"]

    def job(self, job_id: str, *, wait_s: float = 0) -> JobView:
        """``GET /v2/jobs/{id}``; ``wait_s`` (up to 60) waits for the job to finish before answering."""
        return self.request("GET", f"/v2/jobs/{quote(job_id, safe='')}?wait_s={wait_s:g}", None)["job"]

    def wait_job(self, job_id: str, *, timeout_s: Optional[float] = None) -> JobView:
        """Block until the job finishes (``done``, ``cancelled`` or ``failed``); ``JobTimeout`` after ``timeout_s``."""
        deadline = None if timeout_s is None else time.monotonic() + timeout_s
        while True:
            view = self.job(job_id, wait_s=job_wait_s(self.config, deadline))
            if view["status"] in JOB_FINAL:
                return view
            if deadline is not None and time.monotonic() >= deadline:
                raise JobTimeout(f"job {job_id} still {view['status']} after {timeout_s:g} s", job_id=job_id)

    def job_results(self, job_id: str, *, page_size: int = 100) -> Iterator[JobItem]:
        """Every item of the job in input order, finished or not, fetched a page at a time."""
        offset: Optional[int] = 0
        while offset is not None:
            page = self.request("GET", f"/v2/jobs/{quote(job_id, safe='')}/results?offset={offset}&limit={page_size}", None)
            yield from page["items"]
            offset = page.get("next_offset")

    def cancel_job(self, job_id: str) -> JobView:
        """``POST /v2/jobs/{id}/cancel``: stop starting new work; finished items keep their results."""
        return self.request("POST", f"/v2/jobs/{quote(job_id, safe='')}/cancel", None)["job"]

    def delete_job(self, job_id: str) -> Dict[str, Any]:
        """``DELETE /v2/jobs/{id}``: cancel the job if it is running and delete it with its results."""
        return self.request("DELETE", f"/v2/jobs/{quote(job_id, safe='')}", None)

    def jobs(self, *, status: Optional[str] = None, limit: int = 50) -> List[JobView]:
        """``GET /v2/jobs``: this client's jobs, newest first."""
        query = f"?limit={limit}" + (f"&status={status}" if status else "")
        return self.request("GET", f"/v2/jobs{query}", None)["jobs"]

    # ------------------------------------------------------------------ snapshots

    def snapshots(self, url: Optional[str] = None, *, limit: int = 50) -> List[SnapshotMeta]:
        """``GET /v2/snapshots``: this client's snapshots, newest first; with ``url``, that page's history."""
        query = f"?limit={limit}" + (f"&url={quote(url, safe='')}" if url else "")
        return self.request("GET", f"/v2/snapshots{query}", None)["snapshots"]

    def snapshot(self, snapshot_id: str, *, format: str = "markdown", mode: str = "full") -> Snapshot:
        """``GET /v2/snapshots/{id}``: the archived copy, rendered (``markdown``, ``text``) or as stored (``raw``)."""
        path = f"/v2/snapshots/{quote(snapshot_id, safe='')}?format={format}&mode={mode}"
        return self.request("GET", path, None)["snapshot"]

    def snapshot_diff(self, snapshot_id: str, *, against: Optional[str] = None, mode: str = "full") -> Dict[str, Any]:
        """``GET /v2/snapshots/{id}/diff``: a unified diff against ``against`` or the page's previous snapshot."""
        query = f"?mode={mode}" + (f"&against={quote(against, safe='')}" if against else "")
        return self.request("GET", f"/v2/snapshots/{quote(snapshot_id, safe='')}/diff{query}", None)

    def delete_snapshot(self, snapshot_id: str) -> Dict[str, Any]:
        """``DELETE /v2/snapshots/{id}``."""
        return self.request("DELETE", f"/v2/snapshots/{quote(snapshot_id, safe='')}", None)

    # ------------------------------------------------------------------ plumbing

    def _pipeline(self, endpoint: str, urls: Union[str, Iterable[str]], params: Dict[str, Any]) -> Any:
        url_list = [urls] if isinstance(urls, str) else list(urls)
        if not url_list:
            raise ValueError("at least one URL is required")
        if self.config.use_job(len(url_list)):
            return self._via_job(endpoint, url_list, params)
        base = payload_for(self.config, endpoint, params)
        parts = chunks(url_list)
        path = f"/v2/{endpoint}"
        if len(parts) == 1:
            return self.request("POST", path, {**base, "urls": parts[0]})
        with ThreadPoolExecutor(max_workers=min(self.config.max_concurrency, len(parts))) as pool:
            responses = list(pool.map(lambda part: self.request("POST", path, {**base, "urls": part}), parts))
        return merge_pipeline(responses)

    def _via_job(self, endpoint: str, urls: List[str], params: Dict[str, Any]) -> Any:
        """A long URL list as one gateway job: submitted once (idempotently), waited on, read in order, then deleted."""
        job = self.submit_job(endpoint, urls, **params)
        view = self.wait_job(job["id"], timeout_s=self.config.job_timeout_s)
        slots = list(self.job_results(job["id"]))
        try:
            self.delete_job(job["id"])
        except GatewayError:
            pass  # the gateway deletes it after its retention anyway
        return job_response(endpoint, view, slots)

    def request(self, method: str, path: str, payload: Optional[Dict[str, Any]], *,
                idempotency_key: Optional[str] = None) -> Any:
        """One logical call with the retry policy. Usable for endpoints this client has no method for."""
        key = idempotency_key or (new_idempotency_key() if method.upper() == "POST" else None)
        headers, body = encode(self.config, method, payload, key)
        attempt = 0
        while True:
            started = time.monotonic()
            status, request_id = None, None
            with self._slots:
                try:
                    resp = self._http.request(method, self.config.base_url + path, content=body or None, headers=headers)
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
            time.sleep(outcome.delay_s)
            attempt += 1
