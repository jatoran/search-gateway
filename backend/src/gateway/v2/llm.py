"""LLM gateway client for v2 (docs/design/07_V2_API.md, "Models"): decision models (routing, quality gate) and cheap chat models.

Every call is optional to the request it serves: a failure, timeout or open circuit returns a result with
``error`` set and the caller falls back to its deterministic path. Calls are logged with model, latency and
cost, and their spend accumulates in a per-request ledger (``LLMLedger``) that ends up in the v2 response.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import time
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

import httpx

from gateway.v2.settings import get_settings

logger = logging.getLogger("gateway.v2.llm")


@dataclass
class LLMLedger:
    calls: int = 0
    usd: float = 0.0
    failures: int = 0
    by_purpose: Dict[str, float] = field(default_factory=dict)
    billed_to: str = "gateway"      # key_label() of the provider key the calls were billed to

    def add(self, purpose: str, usd: float, ok: bool) -> None:
        self.calls += 1
        self.usd += usd
        if not ok:
            self.failures += 1
        self.by_purpose[purpose] = round(self.by_purpose.get(purpose, 0.0) + usd, 8)


llm_ledger: ContextVar[Optional[LLMLedger]] = ContextVar("v2_llm_ledger", default=None)
# The v2 client a model call is made for. Calls go to the LLM gateway as project "<V2_LLM_PROJECT_ID>:<client>",
# so its per-project usage shows each app's v2 model spend beside the spend of the app's own direct calls.
llm_client: ContextVar[Optional[str]] = ContextVar("v2_llm_client", default=None)
# The caller's own provider key (``X-Provider-Api-Key`` on its v2 request), forwarded on every model call made for the
# request, so the caller's account pays for them instead of the gateway's. It lives only as long as the request (and
# in memory for the caller's jobs, jobs.py); it is never logged, stored or returned, only its key_label().
llm_provider_key: ContextVar[Optional[str]] = ContextVar("v2_llm_provider_key", default=None)


def project_id() -> str:
    base = get_settings().gg_project
    client = llm_client.get()
    return f"{base}:{client}" if client else base


def key_label(key: Optional[str]) -> str:
    """Who model calls are billed to, safe to log and return: ``caller:<first 10 hex of the key's SHA-256>``, or
    ``gateway`` for the gateway's own key."""
    if not key:
        return "gateway"
    return "caller:" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:10]


@dataclass
class LLMResult:
    ok: bool
    data: Any = None
    usd: float = 0.0
    latency_ms: int = 0
    error: Optional[str] = None


class LLMClient:
    """Thin async client with a consecutive-failure circuit (5 failures -> 60 s open)."""

    FAILURE_THRESHOLD = 5
    OPEN_SECONDS = 60.0

    def __init__(self) -> None:
        self._client: Optional[httpx.AsyncClient] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._consecutive_failures = 0
        self._open_until = 0.0

    def _http(self) -> httpx.AsyncClient:
        # A pooled client belongs to the event loop that created it; rebuild it if the loop changed (test clients,
        # reloads) instead of failing every call with "Event loop is closed".
        loop = asyncio.get_running_loop()
        if self._client is None or self._loop is not loop:
            self._client = httpx.AsyncClient()
            self._loop = loop
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def available(self) -> bool:
        s = get_settings()
        return s.llm_enabled and time.monotonic() >= self._open_until

    async def _post(self, route: str, body: Dict[str, Any], timeout: float, purpose: str) -> LLMResult:
        s = get_settings()
        if not s.llm_enabled:
            return LLMResult(ok=False, error="llm_disabled")
        if time.monotonic() < self._open_until:
            return LLMResult(ok=False, error="llm_circuit_open")
        started = time.perf_counter()
        status: Any = None
        headers = {"X-Project-Id": project_id(), "Content-Type": "application/json"}
        provider_key = llm_provider_key.get()
        if provider_key:
            headers["X-Provider-Api-Key"] = provider_key
        try:
            r = await self._http().post(f"{s.gg_url}{route}", json=body, timeout=timeout, headers=headers)
            status = r.status_code
            data = r.json() if r.headers.get("content-type", "").startswith("application/json") else {"raw": r.text[:500]}
            ok = r.status_code < 400
        except Exception as e:  # network, timeout, bad JSON
            data, ok = {"error": repr(e)[:300]}, False
        ms = int((time.perf_counter() - started) * 1000)
        usd = float((data or {}).get("usd_estimate") or 0.0) if isinstance(data, dict) else 0.0
        # The circuit is about the LLM gateway itself. A model or its provider failing behind it
        # (provider_error, a 4xx about this request) is answered and does not count: the caller may try another model.
        gg_error = (data or {}).get("error") if isinstance(data, dict) else None
        upstream = isinstance(gg_error, dict) and gg_error.get("code") in ("provider_error", "model_unavailable")
        if ok or upstream or (status is not None and status < 500):
            self._consecutive_failures = 0
        else:
            self._consecutive_failures += 1
            if self._consecutive_failures >= self.FAILURE_THRESHOLD:
                self._open_until = time.monotonic() + self.OPEN_SECONDS
                logger.warning("llm circuit opened", extra={"extra_fields": {"component": "v2_llm", "route": route,
                                                                              "open_seconds": self.OPEN_SECONDS}})
        ledger = llm_ledger.get()
        if ledger is not None:
            ledger.add(purpose, usd, ok)
        err = None if ok else str((data or {}).get("error") or data)[:300]
        logger.info("llm call", extra={"extra_fields": {"component": "v2_llm", "route": route, "model": body.get("model"),
                                                       "purpose": purpose, "project": project_id(), "status": status, "ok": ok, "ms": ms,
                                                       "usd": usd, "billed_to": key_label(provider_key),
                                                       **({"error": err} if err else {})}})
        return LLMResult(ok=ok, data=data, usd=usd, latency_ms=ms, error=err)

    async def decide(self, model: str, state: str, questions: Dict[str, Any], *, purpose: str) -> LLMResult:
        res = await self._post("/v1/decisions", {"model": model, "state": state, "questions": questions},
                               get_settings().decision_timeout_s, purpose)
        if res.ok:
            res.data = (res.data or {}).get("answers") or {}
        return res

    async def chat_json(self, model: str, messages: List[Dict[str, Any]], *, purpose: str, max_output_tokens: int = 4000,
                        thinking: Optional[Dict[str, Any]] = None) -> LLMResult:
        body: Dict[str, Any] = {"model": model, "messages": messages, "temperature": 0.0, "json_mode": True,
                                "max_output_tokens": max_output_tokens}
        if thinking:
            body["thinking"] = thinking
        res = await self._post("/v1/chat", body, get_settings().chat_timeout_s, purpose)
        if not res.ok:
            return res
        content = (((res.data or {}).get("output") or {}).get("content") or "").strip()
        if content.startswith("```"):
            content = content.strip("`")
            content = content[content.find("\n") + 1:] if "\n" in content else content
        try:
            res.data = json.loads(content)
        except ValueError:
            res.ok, res.error, res.data = False, "unparseable_json", None
        return res

    async def chat_structured(self, model: str, messages: List[Dict[str, Any]], schema: Dict[str, Any], *, name: str,
                              purpose: str, max_output_tokens: int = 4000,
                              thinking: Optional[Dict[str, Any]] = None) -> LLMResult:
        """A chat answer constrained to ``schema`` (strict JSON Schema structured output). ``data`` is the parsed
        object; ``truncated`` answers keep their raw text in ``error`` for the caller's repair attempt."""
        body: Dict[str, Any] = {"model": model, "messages": messages, "temperature": 0.0,
                                "max_output_tokens": max_output_tokens,
                                "response_format": {"type": "json_schema",
                                                    "json_schema": {"name": name, "strict": True, "schema": schema}}}
        if thinking:
            body["thinking"] = thinking
        res = await self._post("/v1/chat", body, get_settings().chat_timeout_s, purpose)
        if not res.ok:
            return res
        raw = res.data or {}
        content = ((raw.get("output") or {}).get("content") or "").strip()
        if content.startswith("```"):
            content = content.strip("`")
            content = content[content.find("\n") + 1:] if "\n" in content else content
        parsed = parse_json_object(content)
        if parsed is not None:
            res.data = parsed
        else:
            res.ok, res.data = False, None
            res.error = ("truncated:" if raw.get("truncated") else "unparseable_json:") + content[-20000:]
        return res

    async def rerank(self, model: str, query: str, documents: List[str], *, top_n: int, purpose: str) -> LLMResult:
        """Indexes of ``documents`` ordered most relevant first (``data``: list of ints)."""
        res = await self._post("/v1/rerank", {"model": model, "query": query, "documents": documents, "top_n": top_n},
                               get_settings().decision_timeout_s * 2, purpose)
        if res.ok:
            res.data = [r.get("index") for r in (res.data or {}).get("results") or [] if isinstance(r.get("index"), int)]
        return res

    async def transcribe_image(self, model: str, png: bytes, *, purpose: str, max_output_tokens: int = 4000) -> LLMResult:
        b64 = base64.b64encode(png).decode()
        messages = [{"role": "user", "content": [
            {"type": "text", "text": "Transcribe all text on this scanned page as Markdown. Keep tables as Markdown tables. "
                                     "Output only the transcription."},
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}}]}]
        res = await self._post("/v1/chat", {"model": model, "messages": messages, "temperature": 0.0,
                                            "max_output_tokens": max_output_tokens}, get_settings().chat_timeout_s, purpose)
        if res.ok:
            res.data = (((res.data or {}).get("output") or {}).get("content") or "").strip()
        return res


def parse_json_object(content: str) -> Optional[Any]:
    """The JSON value at the start of ``content``, tolerating raw control characters inside strings (copied from
    PDFs and tables) and anything after the value; None when there is no complete value."""
    if not content:
        return None
    try:
        return json.JSONDecoder(strict=False).raw_decode(content)[0]
    except ValueError:
        return None


_CLIENT: Optional[LLMClient] = None


def get_llm() -> LLMClient:
    global _CLIENT
    if _CLIENT is None:
        _CLIENT = LLMClient()
    return _CLIENT


def set_llm(client: Optional[LLMClient]) -> None:
    """Tests inject a fake client."""
    global _CLIENT
    _CLIENT = client
