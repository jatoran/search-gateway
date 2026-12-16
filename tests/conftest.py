"""Make the in-repo ``gateway`` package importable for tests run via pytest.

Mirrors ``sitecustomize.py`` (which Python only auto-loads for direct script runs):
prepend ``backend/src`` to ``sys.path`` so ``import gateway...`` resolves regardless
of how pytest was invoked.
"""
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(__file__))
# backend/src: the gateway; clients/python: the v2 client library, tested against the real app.
for _path in (os.path.join(_ROOT, "backend", "src"), os.path.join(_ROOT, "clients", "python")):
    if os.path.isdir(_path) and _path not in sys.path:
        sys.path.insert(0, _path)
