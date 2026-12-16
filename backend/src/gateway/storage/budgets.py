from datetime import datetime, timedelta, timezone
from typing import Optional, Tuple

from gateway.config.config import ClientOverrides, ProviderCatalog
from gateway.storage.storage import db_conn


def _sum_usd_since(client_id: str, since_epoch: int) -> float:
    cur = db_conn.cursor()
    cur.execute(
        "SELECT COALESCE(SUM(usd_estimate),0) FROM usage_events WHERE client_id=? AND ts>=?",
        (client_id, since_epoch),
    )
    row = cur.fetchone()
    return float(row[0] or 0.0)


def budget_remaining_usd(overrides: ClientOverrides, client_id: str) -> Tuple[Optional[float], Optional[str]]:
    # Check budgets table first
    cur = db_conn.cursor()
    cur.execute("SELECT daily_usd_limit FROM budgets WHERE client_id=? AND provider=?", (client_id, "__global__"))
    row = cur.fetchone()
    daily = float(row[0]) if row and row[0] is not None else None
    if daily is None:
        cfg = overrides.for_client(client_id) or {}
        budgets = cfg.get("budgets", {}) or {}
        daily = budgets.get("daily_usd")
    if daily is None:
        return None, None
    now = datetime.now(timezone.utc)
    sod = datetime(now.year, now.month, now.day, tzinfo=timezone.utc)
    import time as _t
    spent = _sum_usd_since(client_id, int(sod.timestamp()))
    remaining = max(0.0, float(daily) - spent)
    reset_at = (sod + timedelta(days=1)).isoformat()
    return remaining, reset_at


def monthly_units_remaining(catalog: ProviderCatalog, provider: str, client_id: str, *, catalog_cap: bool = True) -> Optional[float]:
    # Use budgets table override if present; else catalog monthly_cap
    cur = db_conn.cursor()
    cur.execute("SELECT monthly_units_limit FROM budgets WHERE client_id=? AND provider=?", (client_id, provider))
    row = cur.fetchone()
    cap = float(row[0]) if row and row[0] is not None else None
    if cap is None and catalog_cap:
        providers = catalog.get_providers()
        prov = providers.get(provider, {})
        cap = prov.get("limits", {}).get("monthly_cap")
    if cap is None:
        return None
    # start of month UTC
    now = datetime.now(timezone.utc)
    som = datetime(now.year, now.month, 1, tzinfo=timezone.utc)
    cur = db_conn.cursor()
    cur.execute(
        "SELECT COALESCE(SUM(units_used),0) FROM usage_events WHERE client_id=? AND provider=? AND ts>=?",
        (client_id, provider, int(som.timestamp())),
    )
    used = float(cur.fetchone()[0] or 0.0)
    return max(0.0, float(cap) - used)
