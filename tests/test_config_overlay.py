"""Local overlays of the catalog and the client overrides, and the gateway without its optional route modules."""
import textwrap

import yaml

from gateway.config.config import ClientOverrides, ProviderCatalog


def _write(path, text):
    path.write_text(textwrap.dedent(text), encoding="utf-8")


CATALOG = """
providers:
  brave: { display_name: Brave, ops: ["search:web"], limits: { rps: 1, monthly_cap: 2000 } }
  tavily: { display_name: Tavily, ops: ["search:web"], limits: { rpm: 100 } }
"""
CATALOG_LOCAL = """
providers:
  brave: { limits: { rps: 20 } }
  mine: { display_name: Mine, ops: ["search:web"] }
"""


def test_overlay_merges_key_by_key(tmp_path):
    _write(tmp_path / "catalog.yaml", CATALOG)
    _write(tmp_path / "catalog.local.yaml", CATALOG_LOCAL)
    providers = ProviderCatalog(str(tmp_path / "catalog.yaml")).get_providers()
    assert providers["brave"]["limits"] == {"rps": 20, "monthly_cap": 2000}
    assert providers["brave"]["display_name"] == "Brave"
    assert providers["tavily"]["limits"] == {"rpm": 100}
    assert providers["mine"]["display_name"] == "Mine"


def test_without_an_overlay_the_file_is_used_alone(tmp_path):
    _write(tmp_path / "catalog.yaml", CATALOG)
    catalog = ProviderCatalog(str(tmp_path / "catalog.yaml"))
    assert catalog.data == yaml.safe_load(CATALOG)


def test_client_overrides_take_an_overlay(tmp_path):
    _write(tmp_path / "clients.yaml", "clients: { example-app: { budgets: { daily_usd: 10 } } }")
    _write(tmp_path / "clients.local.yaml", "clients: { my-app: { budgets: { daily_usd: 1 } } }")
    overrides = ClientOverrides(str(tmp_path / "clients.yaml"))
    assert overrides.for_client("example-app") == {"budgets": {"daily_usd": 10}}
    assert overrides.for_client("my-app") == {"budgets": {"daily_usd": 1}}


def test_saving_the_catalog_never_copies_the_overlay_into_it(tmp_path):
    path = tmp_path / "catalog.yaml"
    _write(path, CATALOG)
    _write(tmp_path / "catalog.local.yaml", CATALOG_LOCAL)
    catalog = ProviderCatalog(str(path))
    catalog.touch_pricing_refreshed(ts="2026-01-01T00:00:00Z")

    saved = yaml.safe_load(path.read_text(encoding="utf-8"))["providers"]
    assert set(saved) == {"brave", "tavily"}
    assert saved["brave"]["limits"] == {"rps": 1, "monthly_cap": 2000}
    assert {p["pricing_last_refreshed_at"] for p in saved.values()} == {"2026-01-01T00:00:00Z"}
    assert catalog.get_providers()["mine"]["pricing_last_refreshed_at"] == "2026-01-01T00:00:00Z"
    assert catalog.get_providers()["brave"]["limits"]["rps"] == 20


def test_gateway_runs_without_the_optional_modules(monkeypatch):
    """A build without ``gateway.local`` serves the shipped providers and endpoints, and nothing else."""
    from gateway.adapters.reddit_composite import RedditCompositeAdapter
    from gateway.config.registry import ProviderRegistry
    from gateway.routers import api
    from gateway.util import local_modules
    from gateway.util.reddit_media import link_resolver

    monkeypatch.setattr(local_modules, "find_spec", lambda name: None)
    monkeypatch.setenv("REDDIT_BACKEND", "not-a-backend")
    assert local_modules.local_module("routes") is None
    assert link_resolver("test-agent") is None
    registry = ProviderRegistry(ProviderCatalog("provider-catalog.yaml"))
    assert isinstance(registry.get("reddit"), RedditCompositeAdapter)
    shipped = set(ProviderCatalog("provider-catalog.yaml")._shipped["providers"])
    assert set(registry.adapters) - shipped <= {"headless"}, "the built-in fetcher is the only adapter without a catalog entry"

    paths = {route.path for route in api.create_app().routes}
    assert {"/v1/search", "/v2/search", "/v1/egress/vpn"} <= paths


def test_a_broken_local_module_fails_at_startup(tmp_path, monkeypatch):
    """Present but broken must raise, not vanish."""
    import sys

    import pytest

    from gateway.util import local_modules

    package = tmp_path / "broken_local_package"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "routes.py").write_text("raise RuntimeError('broken')", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(local_modules, "PACKAGE", "broken_local_package")
    with pytest.raises(RuntimeError, match="broken"):
        local_modules.local_module("routes")
    assert local_modules.local_module("links") is None
    sys.modules.pop("broken_local_package", None)
