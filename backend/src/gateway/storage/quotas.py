"""Persistent, gateway-wide request quotas. Never release an upstream reservation."""

import logging
import math
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from gateway.config.config import effective_limits

log = logging.getLogger("gateway.quotas")


def quota_window(period, timezone_name, now):
    local = datetime.fromtimestamp(now, ZoneInfo(timezone_name))
    start = local.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "daily":
        end = start + timedelta(days=1)
    else:
        start = start.replace(day=1)
        end = (start.replace(day=28) + timedelta(days=4)).replace(day=1)
    return int(start.timestamp()), int(end.timestamp())


class ProviderQuotaExceeded(Exception):
    status_code = 429

    def __init__(self, provider, exhausted, now=None):
        self.provider = provider
        self.exhausted = exhausted
        # All exhausted windows must reset before this provider can be retried.
        limiting = max(exhausted, key=lambda q: q["reset_epoch"])
        self.retry_after = max(1, math.ceil(limiting["reset_epoch"] - (time.time() if now is None else now)))
        self.detail = {
            "code": "provider_quota_exhausted",
            "message": "provider request quota exhausted",
            "provider": provider,
            **{k: v for k, v in limiting.items() if k != "reset_epoch"},
        }
        super().__init__(f"{provider} {limiting['period']} quota exhausted")


class ProviderQuotas:
    def __init__(self, catalog, overrides, db_path):
        self.catalog = catalog
        self.overrides = overrides
        self.db_path = db_path
        self.validate()
        with closing(self._connect()) as conn, conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS provider_quota_usage (
                provider TEXT NOT NULL, period TEXT NOT NULL, start_epoch INTEGER NOT NULL,
                used INTEGER NOT NULL, reset_epoch INTEGER NOT NULL,
                refusals INTEGER NOT NULL DEFAULT 0, last_log REAL NOT NULL DEFAULT 0,
                suppressed INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(provider, period, start_epoch))""")
            conn.execute("CREATE INDEX IF NOT EXISTS usage_provider_ts ON usage_events(provider, ts)")
        log.info("provider quotas initialized", extra={"extra_fields": {"component": "provider_quotas", "providers": list(self.catalog.get_providers())}})

    def _connect(self):
        return sqlite3.connect(self.db_path, timeout=10)

    def validate(self):
        for provider in self.catalog.get_providers():
            ZoneInfo(self.catalog.effective_provider(provider).get("quota_timezone", "UTC"))
            for client in [""] + list(self.overrides.data.get("clients", {})):
                limits = effective_limits(self.catalog, self.overrides, client, provider)
                for key in ("daily_cap", "monthly_cap"):
                    cap = limits.get(key)
                    if cap is not None and (isinstance(cap, bool) or not isinstance(cap, int) or cap < 0):
                        raise ValueError(f"{provider} {key} must be a nonnegative integer or null")

    def _windows(self, provider, client_id, now):
        cfg = self.catalog.effective_provider(provider)
        zone = cfg.get("quota_timezone", "UTC")
        limits = effective_limits(self.catalog, self.overrides, client_id, provider)
        result = []
        for period in ("daily", "monthly"):
            cap = limits.get(f"{period}_cap")
            # Google billing needs the daily ordinal even on an uncapped plan.
            if cap is None and not (provider == "google_cse" and period == "daily"):
                continue
            start, end = quota_window(period, zone, now)
            result.append({"period": period, "cap": cap, "timezone": zone,
                           "start_epoch": start, "reset_epoch": end,
                           "reset_at": datetime.fromtimestamp(end, timezone.utc).isoformat()})
        return result

    def _used(self, conn, provider, window):
        key = (provider, window["period"], window["start_epoch"])
        row = conn.execute("SELECT used FROM provider_quota_usage WHERE provider=? AND period=? AND start_epoch=?", key).fetchone()
        if row is not None:
            return row[0]
        # Bootstrap a new window from retained legacy events. New response summaries
        # carry quota_summary, so only actual upstream events are counted once.
        used = conn.execute("""SELECT COUNT(*) FROM usage_events
            WHERE provider=? AND ts>=? AND ts<?
              AND COALESCE(json_extract(response_meta, '$.cache_hit'), 0)=0
              AND COALESCE(json_extract(response_meta, '$.quota_summary'), 0)=0
              AND COALESCE(error_code, '') NOT IN
                  ('provider_quota_exhausted','rate_limited','budget_exceeded','monthly_cap_exceeded','circuit_open','provider_disabled')""",
            (provider, window["start_epoch"], window["reset_epoch"])).fetchone()[0]
        conn.execute("INSERT INTO provider_quota_usage(provider,period,start_epoch,used,reset_epoch) VALUES(?,?,?,?,?)",
                     (*key, used, window["reset_epoch"]))
        if used:
            log.info("provider quota seeded", extra={"extra_fields": {"provider": provider, "period": window["period"], "used": used, "reset_at": window["reset_at"]}})
        return used

    def _access(self, provider, client_id, reserve, now, request_id):
        windows = self._windows(provider, client_id, time.time() if now is None else now)
        if not windows:
            return []
        exhausted = []
        with closing(self._connect()) as conn, conn:
            # Separate connections + BEGIN IMMEDIATE serialize the entire check and
            # increment across threads/processes, including first-use bootstrap.
            conn.execute("BEGIN IMMEDIATE")
            # Resolve the boundary after waiting for the write lock, not before.
            now = time.time() if now is None else now
            windows = self._windows(provider, client_id, now)
            for window in windows:
                window["used"] = self._used(conn, provider, window)
                if window["cap"] is not None and window["used"] >= window["cap"]:
                    exhausted.append(window)
            if reserve and exhausted:
                for window in exhausted:
                    key = (provider, window["period"], window["start_epoch"])
                    last_log, suppressed = conn.execute("SELECT last_log,suppressed FROM provider_quota_usage WHERE provider=? AND period=? AND start_epoch=?", key).fetchone()
                    emit = now - last_log >= 60
                    conn.execute("UPDATE provider_quota_usage SET refusals=refusals+1, last_log=?, suppressed=? WHERE provider=? AND period=? AND start_epoch=?",
                                 (now if emit else last_log, 0 if emit else suppressed + 1, *key))
                    if emit:
                        log.warning("provider quota refused", extra={"extra_fields": {"component": "provider_quotas", "code": "provider_quota_exhausted", "provider": provider, "client_id": client_id, "request_id": request_id, "period": window["period"], "cap": window["cap"], "used": window["used"], "reset_at": window["reset_at"], "suppressed": suppressed}})
            elif reserve is True:
                for window in windows:
                    conn.execute("UPDATE provider_quota_usage SET used=used+1 WHERE provider=? AND period=? AND start_epoch=?",
                                 (provider, window["period"], window["start_epoch"]))
                    window["used"] += 1
        if reserve and exhausted:
            raise ProviderQuotaExceeded(provider, [{k: v for k, v in w.items() if k != "start_epoch"} for w in exhausted], now)
        if reserve is True:
            log.info("provider quota reserved", extra={"extra_fields": {"component": "provider_quotas", "provider": provider, "client_id": client_id, "request_id": request_id, "quotas": windows}})
        return [{k: v for k, v in w.items() if k != "start_epoch"} for w in windows]

    def reserve(self, provider, client_id="", request_id="", now=None):
        return self._access(provider, client_id, True, now, request_id)

    def snapshot(self, provider, client_id="", now=None):
        return self._access(provider, client_id, False, now, "")

    def check(self, provider, client_id="", request_id=""):
        """Non-consuming routing check; the final reservation remains authoritative."""
        return self._access(provider, client_id, "check", None, request_id)
