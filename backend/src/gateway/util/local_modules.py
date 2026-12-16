"""Optional modules a deployment keeps beside the shipped code, in the package ``gateway.local``.

The gateway asks for each by name and runs without the ones it does not find, as it does without a
``provider-catalog.local.yaml``. The names it asks for:

* ``links``      ``LinkResolver(user_agent)``: media of further linked sites (``util/reddit_media.py``)
* ``providers``  ``adapters()``: further provider adapters by name; ``REDDIT_BACKENDS``: further values of
  ``REDDIT_BACKEND``, each with its adapter factory (``config/registry.py``)
* ``routes``     ``register(app, registry, limiter)``: further endpoints, returning their circuit breakers by name
  (``routers/api.py``)

A module that is present but broken raises, so it fails at startup instead of vanishing.
"""
from __future__ import annotations

from importlib import import_module
from importlib.util import find_spec
from types import ModuleType
from typing import Optional

PACKAGE = "gateway.local"


def local_module(name: str) -> Optional[ModuleType]:
    """``gateway.local.<name>``, or None in a build without it."""
    if find_spec(PACKAGE) is None or find_spec(f"{PACKAGE}.{name}") is None:
        return None
    return import_module(f"{PACKAGE}.{name}")
