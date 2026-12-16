"""The provider catalog and the per-client overrides, each a YAML file with an optional local overlay.

``provider-catalog.yaml`` and ``client-overrides.yaml`` hold what ships with the gateway. A file beside either with
``.local`` before its extension (``client-overrides.local.yaml``) is merged over it, key by key, so one deployment's
own clients, limits and providers stay out of the shipped files.
"""
import logging
import os
from typing import Any, Dict, Tuple

import yaml
import json
from copy import deepcopy
from jsonschema import validate, ValidationError

logger = logging.getLogger(__name__)


def load_yaml(path: str) -> Dict[str, Any]:
    if not os.path.exists(path):
        return {}
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def local_overlay_path(path: str) -> str:
    root, ext = os.path.splitext(path)
    return f"{root}.local{ext}"


def merge_overlay(base: Any, overlay: Any) -> Any:
    """``overlay`` over ``base``: mappings merge key by key, anything else (lists included) is replaced."""
    if isinstance(base, dict) and isinstance(overlay, dict):
        return {**base, **{k: merge_overlay(base.get(k), v) for k, v in overlay.items()}}
    return deepcopy(overlay)


def load_layered(path: str, fallback_path: str, kind: str) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """(shipped file, shipped file with its local overlay) for ``path``, or for ``fallback_path`` when ``path`` is
    missing or empty."""
    base, used = load_yaml(path), path
    if not base and path != fallback_path:
        base, used = load_yaml(fallback_path), fallback_path
    overlay_path = local_overlay_path(used)
    overlay = load_yaml(overlay_path)
    logger.info("config loaded", extra={"extra_fields": {
        "component": "config", "kind": kind, "path": used, "found": bool(base),
        "overlay": overlay_path if overlay else None}})
    return base, merge_overlay(base, overlay)


def effective_limits(catalog, overrides, client_id, provider):
    """Catalog defaults < active plan < non-null per-client overrides."""
    limits = dict(catalog.effective_provider(provider).get("limits", {}) or {})
    override = (overrides.for_client(client_id).get("provider_overrides", {}) or {}).get(provider, {})
    limits.update({key: value for key, value in override.items() if value is not None})
    return limits


class ProviderCatalog:
    def __init__(self, path: str, fallback_path: str = "provider-catalog.yaml"):
        self.path = path
        self.fallback_path = fallback_path
        self.data: Dict[str, Any] = {}
        self._last_good: Dict[str, Any] = {}
        self._shipped: Dict[str, Any] = {}
        self._schema_path = os.environ.get(
            "PROVIDER_CATALOG_SCHEMA_PATH",
            os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "..", "config", "schemas", "provider_catalog.schema.json"),
        )
        self.reload()

    def reload(self):
        self._shipped, data = load_layered(self.path, self.fallback_path, "provider_catalog")
        # validate
        try:
            if os.path.exists(self._schema_path):
                with open(self._schema_path, "r", encoding="utf-8") as f:
                    schema = json.load(f)
                validate(instance=data or {}, schema=schema)
        except ValidationError as e:
            # keep last good
            if self._last_good:
                self.data = self._last_good
            else:
                self.data = data or {}
            # surface error
            self.data.setdefault("_validation_error", str(e))
            return False, str(e)
        self.data = data or {}
        self._last_good = deepcopy(self.data)
        return True, None

    def get_providers(self) -> Dict[str, Any]:
        return self.data.get("providers", {})

    def get_fallbacks(self) -> Dict[str, Any]:
        return self.data.get("fallbacks", {})

    def effective_provider(self, name: str) -> Dict[str, Any]:
        base = deepcopy(self.get_providers().get(name, {}))
        plan = base.get("active_plan")
        plans = base.get("plans", {}) or {}
        if plan and plan in plans:
            p = plans[plan]
            # overlay known nested dicts
            for key in ("limits", "pricing_usd", "rights"):
                if key in p:
                    base[key] = {**(base.get(key, {}) or {}), **(p.get(key, {}) or {})}
        return base

    def save(self) -> None:
        """Persist the shipped catalog if its path is writable; the local overlay is never copied into it."""
        try:
            text = yaml.safe_dump(self._shipped, sort_keys=False)
            with open(self.path, "w", encoding="utf-8") as f:
                f.write(text)
        except Exception:
            # best-effort; do not crash callers
            logger.warning("provider catalog not saved", exc_info=True,
                           extra={"extra_fields": {"component": "config", "path": self.path}})

    def touch_pricing_refreshed(self, provider: str | None = None, ts: str | None = None) -> None:
        """Update pricing_last_refreshed_at for one or all providers and persist.

        This does not fetch external pricing; it records a refresh timestamp,
        leaving room for an external fetcher to update pricing_usd/limits prior to reload.
        """
        from gateway.util.common import json_now

        when = ts or json_now()
        for catalog in (self.data, self._shipped):
            provs = catalog.get("providers", {}) or {}
            for name in ([provider] if provider else list(provs)):
                if name in provs:
                    provs[name]["pricing_last_refreshed_at"] = when
            catalog["providers"] = provs
        self._last_good = deepcopy(self.data)
        self.save()


class ClientOverrides:
    def __init__(self, path: str, fallback_path: str = "client-overrides.yaml"):
        self.path = path
        self.fallback_path = fallback_path
        self.data: Dict[str, Any] = {}
        self.reload()

    def reload(self):
        _, self.data = load_layered(self.path, self.fallback_path, "client_overrides")

    def for_client(self, client_id: str) -> Dict[str, Any]:
        return (self.data.get("clients", {}) or {}).get(client_id, {})
