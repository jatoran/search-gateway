"""What the sync and async clients share: configuration, request encoding and signing, the retry policy, error
mapping, and merging the responses of a request that was split into chunks."""
from __future__ import annotations

import email.utils
import hashlib
import hmac
import json
import logging
import os
import random
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

import httpx

from ._version import __version__
from .errors import (AuthError, BudgetExceeded, GatewayError, InvalidRequest, NotFound, RateLimited, ServerError,
                     TransportError, UnanswerableQuery)

logger = logging.getLogger("search_gateway_client")

DEFAULT_BASE_URL = "http://localhost:7083"
MAX_URLS_PER_CALL = 20          # the gateway's per-request URL limit for /v2/extract and /v2/monitor
RETRY_STATUSES = {429, 502, 503, 504}
BACKOFF_BASE_S = 1.0
BACKOFF_CAP_S = 30.0

# App-level defaults set on the client and the endpoints that accept each; a value passed on a call always wins.
APP_DEFAULT_FIELDS: Dict[str, Tuple[str, ...]] = {
    "search": ("purpose",),
    "extract": ("purpose", "max_age_s"),
    "monitor": ("max_age_s",),
    "discover": ("max_age_s",),
}


@dataclass
class Config:
    client_id: str
    base_url: str = DEFAULT_BASE_URL
    api_key: Optional[str] = None
    hmac_secret: Optional[str] = None
    project_id: Optional[str] = None
    purpose: Optional[str] = None
    max_age_s: Optional[int] = None
    defaults: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    timeout_s: float = 300.0
    max_retries: int = 3
    max_retry_wait_s: float = 60.0
    max_concurrency: int = 4
    job_threshold: int = 100            # extract/monitor lists longer than this run as a gateway job; 0 never
    job_timeout_s: Optional[float] = None  # how long a call waits for its job (None: until the job ends)
    # The app's own model-provider key (OpenRouter): the gateway forwards it on every model call a request causes, so
    # the app's account pays for them. Sent with every request; never logged here, never stored by the gateway.
    provider_api_key: Optional[str] = field(default=None, repr=False)

    @classmethod
    def build(cls, client_id: Optional[str], **kw: Any) -> "Config":
        cid = client_id or os.environ.get("SEARCH_GATEWAY_CLIENT_ID")
        if not cid:
            raise ValueError("client_id is required (or set SEARCH_GATEWAY_CLIENT_ID)")
        base = kw.pop("base_url", None) or os.environ.get("SEARCH_GATEWAY_URL") or DEFAULT_BASE_URL
        api_key = kw.pop("api_key", None) or os.environ.get("SEARCH_GATEWAY_API_KEY") or None
        secret = kw.pop("hmac_secret", None) or os.environ.get("SEARCH_GATEWAY_HMAC_SECRET") or None
        provider_key = (kw.pop("provider_api_key", None) or os.environ.get("SEARCH_GATEWAY_PROVIDER_API_KEY") or "").strip()
        defaults = kw.pop("defaults", None) or {}
        unknown = set(defaults) - set(APP_DEFAULT_FIELDS)
        if unknown:
            raise ValueError(f"defaults has unknown endpoints: {sorted(unknown)} (known: {sorted(APP_DEFAULT_FIELDS)})")
        cfg = cls(client_id=cid, base_url=base.rstrip("/"), api_key=api_key, hmac_secret=secret,
                  provider_api_key=provider_key or None, defaults={k: dict(v) for k, v in defaults.items()},
                  **{k: v for k, v in kw.items() if v is not None})
        if cfg.max_concurrency < 1 or cfg.max_retries < 0 or cfg.job_threshold < 0:
            raise ValueError("max_concurrency must be >= 1, max_retries and job_threshold >= 0")
        return cfg

    def use_job(self, n_urls: int) -> bool:
        return bool(self.job_threshold) and n_urls > self.job_threshold


def payload_for(cfg: Config, endpoint: str, params: Dict[str, Any]) -> Dict[str, Any]:
    """The request body: the app's defaults for this endpoint, then the call's parameters; ``None`` values are
    dropped so the gateway's own defaults apply."""
    body: Dict[str, Any] = {}
    for name in APP_DEFAULT_FIELDS.get(endpoint, ()):
        value = getattr(cfg, name)
        if value is not None:
            body[name] = value
    body.update(cfg.defaults.get(endpoint, {}))
    body.update(params)
    return {k: v for k, v in body.items() if v is not None}


def encode(cfg: Config, method: str, payload: Optional[Dict[str, Any]],
           idempotency_key: Optional[str]) -> Tuple[Dict[str, str], bytes]:
    """Headers and body bytes. The body is serialized once so the HMAC signature covers exactly what is sent, on
    every retry."""
    body = b"" if payload is None else json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    headers = {"X-Client-Id": cfg.client_id, "Accept": "application/json",
               "User-Agent": f"search-gateway-client/{__version__} (python)"}
    if payload is not None:
        headers["Content-Type"] = "application/json"
    if cfg.api_key:
        headers["X-Api-Key"] = cfg.api_key
    if cfg.hmac_secret:
        headers["X-Signature"] = hmac.new(cfg.hmac_secret.encode(), body, hashlib.sha256).hexdigest()
    if cfg.project_id:
        headers["X-Project-Id"] = cfg.project_id
    if cfg.provider_api_key:
        headers["X-Provider-Api-Key"] = cfg.provider_api_key
    if idempotency_key and method.upper() == "POST":
        headers["Idempotency-Key"] = idempotency_key
    return headers, body


def new_idempotency_key() -> str:
    return str(uuid.uuid4())


def backoff_s(attempt: int) -> float:
    """Exponential backoff with equal jitter: 1, 2, 4 ... seconds (capped at 30), each between half and full."""
    base = min(BACKOFF_CAP_S, BACKOFF_BASE_S * (2 ** attempt))
    return base / 2 + random.uniform(0, base / 2)


def retry_after_s(resp: httpx.Response) -> Optional[float]:
    raw = resp.headers.get("Retry-After")
    if not raw:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        pass
    try:
        when = email.utils.parsedate_to_datetime(raw)
        return max(0.0, when.timestamp() - time.time())
    except (TypeError, ValueError):
        return None


@dataclass
class Outcome:
    kind: str                           # ok | retry | raise
    data: Any = None
    error: Optional[GatewayError] = None
    delay_s: float = 0.0


def _body(resp: httpx.Response) -> Any:
    try:
        return resp.json()
    except ValueError:
        return {"raw": resp.text[:500]}


def error_for(resp: httpx.Response) -> GatewayError:
    """Map a non-2xx response to the matching exception."""
    body = _body(resp)
    request_id = resp.headers.get("X-Request-Id") or (body.get("request_id") if isinstance(body, dict) else None)
    code, message = None, f"HTTP {resp.status_code}"
    if isinstance(body, dict):
        err, detail = body.get("error"), body.get("detail")
        if isinstance(err, dict):
            code, message = err.get("code"), err.get("message") or message
        elif isinstance(detail, dict):
            code = detail.get("code") or detail.get("error")
            message = detail.get("message") or detail.get("reason") or message
        elif isinstance(detail, str):
            code, message = detail, detail
        elif isinstance(detail, list):  # FastAPI validation errors
            code, message = "validation_error", "; ".join(str(d.get("msg")) for d in detail if isinstance(d, dict))
    kw = dict(status=resp.status_code, code=code, request_id=request_id, retry_after=retry_after_s(resp), body=body)
    s = resp.status_code
    if s == 429:
        if code == "budget_exceeded":
            if isinstance(body, dict):
                body["reset_at"] = resp.headers.get("X-Budget-Reset-At")
            return BudgetExceeded(message, **kw)
        return RateLimited(message, **kw)
    if s in (401, 403):
        return AuthError(message, **kw)
    if s == 404:
        return NotFound(message, **kw)
    if s == 422 and code == "unanswerable_query":
        return UnanswerableQuery(message, **kw)
    if 400 <= s < 500:
        return InvalidRequest(message, **kw)
    return ServerError(message, **kw)


def decide(resp: httpx.Response, attempt: int, cfg: Config) -> Outcome:
    """What to do with one response: return it, retry it, or raise."""
    if 200 <= resp.status_code < 300:
        try:
            return Outcome("ok", data=resp.json())
        except ValueError:
            return Outcome("raise", error=ServerError("response was not JSON", status=resp.status_code,
                                                      request_id=resp.headers.get("X-Request-Id")))
    err = error_for(resp)
    if resp.status_code not in RETRY_STATUSES or isinstance(err, BudgetExceeded) or attempt >= cfg.max_retries:
        return Outcome("raise", error=err)
    wait = err.retry_after if err.retry_after is not None else backoff_s(attempt)
    if wait > cfg.max_retry_wait_s:
        return Outcome("raise", error=err)  # e.g. a provider quota that resets next month
    return Outcome("retry", error=err, delay_s=wait)


def decide_transport(exc: Exception, attempt: int, cfg: Config) -> Outcome:
    err = TransportError(f"{type(exc).__name__}: {exc}"[:300])
    if attempt >= cfg.max_retries:
        return Outcome("raise", error=err)
    return Outcome("retry", error=err, delay_s=backoff_s(attempt))


def log_attempt(method: str, path: str, attempt: int, outcome: Outcome, ms: int, status: Optional[int],
                request_id: Optional[str]) -> None:
    fields = {"method": method, "path": path, "attempt": attempt + 1, "status": status, "ms": ms,
              "request_id": request_id, "outcome": outcome.kind}
    if outcome.kind == "ok":
        logger.info("%s %s -> %s in %d ms (request_id=%s, attempts=%d)", method, path, status, ms, request_id,
                    attempt + 1, extra={"search_gateway": fields})
    elif outcome.kind == "retry":
        fields.update(error=str(outcome.error), retry_in_s=round(outcome.delay_s, 2))
        logger.warning("%s %s failed (%s); retrying in %.1f s", method, path, outcome.error, outcome.delay_s,
                       extra={"search_gateway": fields})
    else:
        fields.update(error=str(outcome.error))
        logger.warning("%s %s failed: %s", method, path, outcome.error, extra={"search_gateway": fields})


def chunks(urls: Sequence[str], size: int = MAX_URLS_PER_CALL) -> List[List[str]]:
    return [list(urls[i:i + size]) for i in range(0, len(urls), size)]


def _add(into: Dict[str, Any], other: Dict[str, Any]) -> None:
    for k, v in (other or {}).items():
        if isinstance(v, bool) or v is None:
            into.setdefault(k, v)
        elif isinstance(v, (int, float)):
            into[k] = round(into.get(k, 0) + v, 8) if isinstance(v, float) else into.get(k, 0) + v
        elif isinstance(v, dict):
            sub = into.setdefault(k, {})
            if isinstance(sub, dict):
                _add(sub, v)


JOB_FINAL = ("done", "cancelled", "failed")
JOB_POLL_S = 30.0                       # each status request waits up to this long for the job to finish


def job_body(cfg: Config, kind: str, urls: Optional[Sequence[str]], requests: Optional[Sequence[Dict[str, Any]]],
             label: Optional[str], params: Dict[str, Any]) -> Dict[str, Any]:
    """``POST /v2/jobs`` body. The app's defaults for ``kind`` apply as for the endpoint: under every URL's options
    for extract and monitor, under every request for search and discover."""
    body: Dict[str, Any] = {"kind": kind, "params": payload_for(cfg, kind, params)}
    if kind in ("extract", "monitor"):
        if not urls or requests is not None:
            raise ValueError(f"a {kind} job takes urls")
        body["urls"] = [urls] if isinstance(urls, str) else list(urls)
    else:
        if not requests or urls is not None:
            raise ValueError(f"a {kind} job takes requests")
        body["requests"] = [dict(r) for r in requests]
    if label is not None:
        body["label"] = label
    return body


def job_wait_s(cfg: Config, deadline: Optional[float]) -> float:
    """How long one status request may wait: the poll interval, inside the HTTP timeout and the caller's deadline."""
    wait = min(JOB_POLL_S, cfg.timeout_s * 0.8)
    if deadline is not None:
        wait = min(wait, deadline - time.monotonic())
    return round(max(0.0, wait), 1)


def job_response(endpoint: str, view: Dict[str, Any], slots: List[Dict[str, Any]]) -> Dict[str, Any]:
    """An extract or monitor response built from a finished job: one item per URL in the caller's order. A URL the
    job did not process (cancelled, past its deadline) gets an error item instead of being dropped."""
    items = []
    for slot in slots:
        result = slot.get("result")
        if isinstance(result, dict):
            items.append(result)
            continue
        error = {"code": f"job_{slot.get('status')}", "message": slot.get("error") or f"the job ended {view.get('status')}"}
        if endpoint == "monitor":
            items.append({"url": slot.get("input"), "state": "unknown", "change": "unknown", "error": error})
        else:
            items.append({"url": slot.get("input"), "status": "error", "error": error})
    started, finished = view.get("created_at") or 0, view.get("finished_at") or 0
    return {"success": view.get("status") == "done", "request_id": view.get("id"), "request_ids": [view.get("id")],
            "api_version": "v2", "job": view, "items": items, "count": len(items), "summary": view.get("summary") or {},
            "cost": view.get("cost") or {}, "latency_ms": max(0, finished - started) * 1000}


def merge_pipeline(responses: List[Dict[str, Any]]) -> Dict[str, Any]:
    """One response for a request that was sent as several chunks, items in the caller's order."""
    if len(responses) == 1:
        return responses[0]
    first = responses[0]
    merged: Dict[str, Any] = {k: v for k, v in first.items() if k not in ("items", "count", "summary", "cost", "latency_ms")}
    merged["items"] = [it for r in responses for it in r.get("items", [])]
    merged["count"] = len(merged["items"])
    merged["request_ids"] = [r.get("request_id") for r in responses]
    merged["summary"], merged["cost"] = {}, {}
    for r in responses:
        _add(merged["summary"], r.get("summary") or {})
        _add(merged["cost"], r.get("cost") or {})
    merged["latency_ms"] = max(int(r.get("latency_ms") or 0) for r in responses)
    merged["success"] = all(r.get("success", True) for r in responses)
    return merged
