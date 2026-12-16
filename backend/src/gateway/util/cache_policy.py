"""Cache keys and replay rules for the `/v1/search` and `/v1/extract` response cache.

Invariant: the response cache only holds payloads that can be replayed, unchanged,
as a complete and successful answer to every request that maps to the same key.

Two rules follow from it.

- Keys identify what was asked for, never how the caller wants the cache used.
  The requested provider, provider list, fallback chain and operation are part of
  the key, because they change who answers and what is returned; `cache_mode` is
  not, because it only steers cache reads and writes.
- An extract response is written only when every item carries real content that
  its provider permits storing. A failed, empty, or rights-restricted item makes
  the whole response uncacheable, and an entry that breaks the rule on read (for
  example one written before this module existed) is treated as a miss.
"""

import os
from typing import Any, Dict, Iterable, Optional

from gateway.models.models import (
    ExtractOptions,
    ExtractRequestModel,
    SearchFilters,
    SearchOptions,
    SearchRequestModel,
)
from gateway.util.common import cache_key_for

# Bumped whenever the key identity changes, so entries written under an older
# identity can never be matched by a new request.
CACHE_KEY_VERSION = 2

# Option fields that only control cache behaviour. Requests that differ only in
# these must share one entry, otherwise a `bypass` refresh writes to a key that no
# `prefer-cache` reader ever looks up.
CACHE_CONTROL_OPTION_FIELDS = frozenset({"cache_mode"})

DEFAULT_SEARCH_TTL_SECONDS = 43200    # 12 h
DEFAULT_EXTRACT_TTL_SECONDS = 172800  # 48 h


def search_cache_ttl(provider_cfg: Optional[Dict[str, Any]] = None, operation: Optional[str] = None) -> int:
    """The provider's own TTL for this operation (catalog ``cache_ttl_seconds``, e.g. a timeline that must
    stay fresh), else the gateway-wide search TTL."""
    per_op = ((provider_cfg or {}).get("cache_ttl_seconds") or {}).get(operation or "")
    if isinstance(per_op, int) and not isinstance(per_op, bool) and per_op > 0:
        return per_op
    return int(os.environ.get("CACHE_TTL_SEARCH_SECONDS", str(DEFAULT_SEARCH_TTL_SECONDS)))


def extract_cache_ttl() -> int:
    return int(os.environ.get("CACHE_TTL_EXTRACT_SECONDS", str(DEFAULT_EXTRACT_TTL_SECONDS)))


def _without_cache_controls(options: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in options.items() if k not in CACHE_CONTROL_OPTION_FIELDS}


def _routing_identity(provider: Optional[str], providers: Optional[Iterable[str]], fallback: Any) -> Dict[str, Any]:
    return {
        "provider": (provider or "auto").lower(),
        "providers": [p.lower() for p in providers] if providers else None,
        "fallback": [p.lower() for p in fallback] if isinstance(fallback, list) else fallback,
    }


def search_cache_key(req: SearchRequestModel) -> str:
    identity = {
        "v": CACHE_KEY_VERSION,
        "operation": req.operation or "search:web",
        **_routing_identity(req.provider, req.providers, req.fallback),
        "query": req.query,
        "filters": (req.filters or SearchFilters()).model_dump(),
        "options": _without_cache_controls((req.options or SearchOptions()).model_dump()),
    }
    return cache_key_for("search", identity)


def extract_cache_key(req: ExtractRequestModel) -> str:
    identity = {
        "v": CACHE_KEY_VERSION,
        "operation": req.operation or "extract:web",
        **_routing_identity(req.provider, req.providers, req.fallback),
        # Order is preserved: items are returned in request order.
        "urls": list(req.urls),
        "options": _without_cache_controls((req.options or ExtractOptions()).model_dump()),
    }
    return cache_key_for("extract", identity)


def unreplayable_extract_item_reason(item: Dict[str, Any]) -> Optional[str]:
    """Why one extract item cannot be stored or replayed, or None when it can."""
    if not isinstance(item, dict):
        return "malformed_item"
    meta = item.get("provider_meta") or {}
    if item.get("content_type") == "error" or (isinstance(meta, dict) and meta.get("error")):
        return "item_error"
    rights = item.get("rights") or {}
    if isinstance(rights, dict) and rights.get("cache_ok") is False:
        return "item_cache_forbidden"
    content = item.get("content")
    if not isinstance(content, str) or not content.strip():
        return "item_empty_content"
    return None


def extract_cache_skip_reason(items: Iterable[Dict[str, Any]], provider_rights: Optional[Dict[str, Any]]) -> Optional[str]:
    """Why a fresh extract response must not be cached, or None to store it."""
    if (provider_rights or {}).get("storage") is False:
        return "provider_storage_forbidden"
    items = list(items)
    if not items:
        return "no_items"
    for item in items:
        reason = unreplayable_extract_item_reason(item)
        if reason:
            return reason
    return None


def cached_extract_replay_problem(payload: Any) -> Optional[str]:
    """Why a cached extract payload must not be served, or None when it is safe."""
    if not isinstance(payload, dict):
        return "malformed_payload"
    if payload.get("rights_limited_storage"):
        # Written by the old slim-storage path: metadata only, content stripped.
        return "rights_limited_storage"
    if payload.get("success") is False or payload.get("error"):
        return "failed_response"
    items = payload.get("items") or []
    if not items:
        return "no_items"
    for item in items:
        reason = unreplayable_extract_item_reason(item)
        if reason:
            return reason
    return None
