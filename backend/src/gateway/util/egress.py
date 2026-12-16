"""
Egress usage of the optional VPN route (``mullvad``): request counts per provider.

The gluetun/Mullvad tunnel is opt-in via ``use_proxy`` and flat-rate, so requests are counted, not bytes.
Rows live in the ``egress_usage`` table (``storage/storage.py``).
"""

import logging
import time
from typing import Any, Dict, Optional

from gateway.storage.storage import record_egress, egress_totals, egress_by_target
from gateway.metrics.metrics import PROXY_REQS

logger = logging.getLogger(__name__)

MULLVAD = "mullvad"


def month_start() -> str:
    return time.strftime("%Y-%m", time.gmtime()) + "-01"


def today() -> str:
    return time.strftime("%Y-%m-%d", time.gmtime())


def range_start(rng: Optional[str]) -> Optional[str]:
    """First day of a ``?range=`` value: ``week`` is the last 7 days, ``all`` has none, else the calendar month."""
    rng = (rng or "month").lower()
    if rng == "all":
        return None
    if rng == "week":
        return time.strftime("%Y-%m-%d", time.gmtime(time.time() - 7 * 86400))
    return month_start()


def record_vpn_request(provider: str) -> None:
    """Record one request that egressed through the Mullvad/gluetun tunnel."""
    try:
        record_egress(MULLVAD, provider, provider, 0, requests=1, attempts=1, day=today())
    except Exception as e:
        logger.warning("record_vpn_request failed: %s", e)
    try:
        PROXY_REQS.labels(provider=provider, egress=MULLVAD, outcome="ok").inc()
    except Exception:
        pass


def vpn_usage(since_day: Optional[str] = None) -> Dict[str, Any]:
    since = since_day or month_start()
    totals = egress_totals(MULLVAD, since_day=since)
    by_provider = egress_by_target(MULLVAD, since_day=since, limit=50)
    return {
        "egress": MULLVAD,
        "since": since,
        "requests": totals["requests"],
        "active": totals["requests"] > 0,
        "by_provider": [{"provider": t["target"], "requests": t["requests"]} for t in by_provider],
    }
