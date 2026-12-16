from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple
import httpx

from gateway.config.config import ProviderCatalog


class PricingRefreshError(Exception):
    pass


async def _fetch_url(url: str, timeout: float = 8.0) -> Tuple[int, str]:
    async with httpx.AsyncClient(timeout=timeout) as client:
        r = await client.get(url)
        return r.status_code, r.text


def _merge_changes(target: Dict[str, Any], updates: Dict[str, Any], keys: List[str]) -> Dict[str, Any]:
    changes: Dict[str, Any] = {}
    for k in keys:
        if k in updates and updates[k] is not None:
            before = target.get(k)
            after = updates[k]
            if before != after:
                target[k] = after
                changes[k] = {"before": before, "after": after}
    return changes


async def refresh_provider_pricing(catalog: ProviderCatalog, provider: str) -> Dict[str, Any]:
    provs = catalog.data.get("providers", {})
    p = provs.get(provider, {})
    if not p:
        raise PricingRefreshError(f"unknown provider {provider}")
    src_urls = p.get("pricing_source_urls", []) or []
    changes: Dict[str, Any] = {}
    # Only run when explicitly allowed to avoid accidental scraping
    import os
    if os.environ.get("ALLOW_PRICING_NETWORK", "false").lower() not in ("1", "true", "yes"):
        return {"skipped": True, "reason": "network_disabled"}

    # Provider-specific heuristics
    async def brave_parse() -> Dict[str, Any]:
        # Placeholder: attempt to find numeric prices in JSON if any URL returns JSON
        pricing_usd = dict(p.get("pricing_usd", {}) or {})
        limits = dict(p.get("limits", {}) or {})
        for url in src_urls:
            try:
                code, body = await _fetch_url(url)
                if code >= 400:
                    continue
                # Try JSON first
                try:
                    import json
                    data = json.loads(body)
                    # Example heuristic fields (depends on real API)
                    if isinstance(data, dict):
                        # noop unless known shape provided by operator
                        pass
                except Exception:
                    # fallback: no-op on HTML pages
                    pass
            except Exception:
                continue
        return {"pricing_usd": pricing_usd, "limits": limits}

    async def tavily_parse() -> Dict[str, Any]:
        pricing_usd = dict(p.get("pricing_usd", {}) or {})
        limits = dict(p.get("limits", {}) or {})
        for url in src_urls:
            try:
                code, body = await _fetch_url(url)
                if code >= 400:
                    continue
                # No-op; Tavily docs are HTML; rely on manual updates unless JSON source is added
                _ = body
            except Exception:
                continue
        return {"pricing_usd": pricing_usd, "limits": limits}

    updates: Dict[str, Any]
    if provider == "brave":
        updates = await brave_parse()
    elif provider == "tavily":
        updates = await tavily_parse()
    else:
        updates = {}

    # Merge
    merged_changes = {}
    merged_changes.update(_merge_changes(p, updates, ["pricing_usd", "limits"]))
    provs[provider] = p
    catalog.data["providers"] = provs
    return {"changes": merged_changes, "source_urls": src_urls}


async def refresh_all_pricing(catalog: ProviderCatalog) -> Dict[str, Any]:
    out: Dict[str, Any] = {"providers": {}}
    for provider in list((catalog.data.get("providers", {}) or {}).keys()):
        res = await refresh_provider_pricing(catalog, provider)
        out["providers"][provider] = res
    return out

