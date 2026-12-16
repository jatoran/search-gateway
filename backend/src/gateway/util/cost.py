from typing import Any, Dict, Tuple, Optional

from gateway.config.config import ProviderCatalog


def estimate_cost(
    catalog: ProviderCatalog,
    provider: str,
    action: str,
    req: Dict[str, Any],
    *,
    tier_used: Optional[str] = None,
    tier_info: Optional[Dict[str, Any]] = None,
    is_payg: bool = False,
    daily_used: Optional[int] = None,
) -> Tuple[str, float, float]:
    """Estimate cost for a request.

    Args:
        catalog: Provider catalog for pricing info
        provider: Provider name (brave, tavily, etc.)
        action: Action being performed (search, extract, etc.)
        req: Request dictionary
        tier_used: For Brave, which tier was used ("free" or "base_ai").
                   Free tier requests cost $0.
        tier_info: For Brave, detailed tier info dict with keys:
                   tier, within_free_quota, base_ai_month_count.
                   Base tier's first 1,000 requests/month are free.
        is_payg: For Tavily, whether pay-as-you-go is enabled.
                 If False, requests using free credits cost $0.

    Returns:
        Tuple of (unit, value, usd_cost)
    """
    p = catalog.effective_provider(provider)
    units_map = p.get("units", {}) or {}
    pricing = p.get("pricing_usd", {}) or {}
    credits_per = p.get("credits_per", {}) or {}

    if provider == "x" and action == "search":
        # The logged-out page is free; the X API backstop charges per post/user returned, which the adapter
        # adds to the request's context as it settles each call (x_store keeps the authoritative ledger).
        from gateway.util.quota import quota_context
        ctx = quota_context.get()
        return "request", 1.0, ctx.costs.get(provider, 0.0) if ctx else 0.0

    if provider == "google_cse" and action == "search":
        if daily_used is None:
            from gateway.util.quota import quota_context
            ctx = quota_context.get()
            return "query", 1.0, ctx.costs.get(provider, 0.0) if ctx else 0.0
        # Billing is independent of active_plan and quota overrides.
        return "query", 1.0, 0.005 if daily_used > 100 else 0.0
    
    if provider == "brave" and action == "search":
        unit = units_map.get("search:web", "request")
        value = 1.0
        effective_tier = (tier_info or {}).get("tier", tier_used) if tier_info else tier_used
        within_free_quota = (tier_info or {}).get("within_free_quota", True) if tier_info else True

        if effective_tier == "free" or effective_tier is None:
            usd = 0.0
        elif within_free_quota:
            # base_ai but within the 1,000 free monthly requests
            usd = 0.0
        else:
            # base_ai, past the free quota: $5/1,000 = $0.005/request
            usd = float(pricing.get("search:web", 0.005)) * value
        return unit, value, usd
    
    if provider == "tavily" and action == "search":
        opts = req.get("options") or {}
        depth = opts.get("depth") or "basic"
        key = f"search:web:{depth}"
        meta = credits_per.get(key, {"credits": 1})
        value = float(meta.get("credits", 1))
        # Only charge if pay-as-you-go is enabled
        # Free plan has 1000 credits/month included at no cost
        if is_payg:
            usd = float(pricing.get("credit", 0.0)) * value
        else:
            usd = 0.0
        return "credit", value, usd
    
    if provider == "tavily" and action == "extract":
        opts = req.get("options") or {}
        depth = opts.get("extract_depth") or "basic"
        urls = req.get("urls") or []
        per_key = f"extract:web:{depth}"
        meta = credits_per.get(per_key, {"credits": 1, "per": "5_urls"})
        per = meta.get("per", "5_urls")
        group = 5 if per.endswith("urls") else 5
        groups = max(1, (len(urls) + group - 1) // group)
        value = float(meta.get("credits", 1)) * groups
        # Only charge if pay-as-you-go is enabled
        if is_payg:
            usd = float(pricing.get("credit", 0.0)) * value
        else:
            usd = 0.0
        return "credit", value, usd
    
    return "request", 1.0, 0.0


def estimate_cost_with_breakdown(
    catalog: ProviderCatalog,
    provider: str,
    action: str,
    req: Dict[str, Any],
    *,
    tier_used: Optional[str] = None,
    tier_info: Optional[Dict[str, Any]] = None,
    is_payg: bool = False,
) -> Tuple[str, float, float, Optional[Dict[str, Any]]]:
    """Estimate cost with detailed breakdown for complex pricing.

    Args:
        catalog: Provider catalog for pricing info
        provider: Provider name
        action: Action being performed
        req: Request dictionary
        tier_used: For Brave, which tier was used
        tier_info: For Brave, detailed tier info dict
        is_payg: For Tavily, whether pay-as-you-go is enabled

    Returns:
        Tuple of (unit, value, usd_cost, breakdown_dict)
    """
    unit, value, usd = estimate_cost(catalog, provider, action, req, tier_used=tier_used, tier_info=tier_info, is_payg=is_payg)
    breakdown: Optional[Dict[str, Any]] = None
    
    if provider == "brave" and action == "grounding":
        p = catalog.get_providers().get(provider, {})
        pricing = p.get("pricing_usd", {}) or {}
        
        # Grounding API is only available on paid tiers
        # If using free tier, no cost
        if tier_used == "free":
            return "request", 1.0, 0.0, {"components": [], "total_usd": 0.0}
        
        q_usd = float(pricing.get("ai:grounding:query", 0.0))
        in_token_usd = float(pricing.get("ai:grounding:input_token", 0.0))
        out_token_usd = float(pricing.get("ai:grounding:output_token", 0.0))
        opts = req.get("options", {}) or {}
        in_tokens = float(opts.get("input_tokens", 0))
        out_tokens = float(opts.get("output_tokens", 0))
        components = []
        if q_usd:
            components.append({"key": "ai:grounding:query", "unit": "request", "value": 1, "usd": q_usd})
        if in_token_usd and in_tokens:
            components.append({"key": "ai:grounding:input_token", "unit": "token", "value": in_tokens, "usd": in_tokens * in_token_usd})
        if out_token_usd and out_tokens:
            components.append({"key": "ai:grounding:output_token", "unit": "token", "value": out_tokens, "usd": out_tokens * out_token_usd})
        total = sum(c.get("usd", 0.0) for c in components)
        breakdown = {"components": components, "total_usd": total}
        unit = "request"
        value = 1.0
        usd = total if total else usd
        
    return unit, value, usd, breakdown
