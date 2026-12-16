"""
Ensure local package imports resolve without setting PYTHONPATH.
Python auto-imports this module if it is present on sys.path.
"""
import os
import sys

repo_root = os.path.dirname(__file__)
backend_src = os.path.join(repo_root, "backend", "src")
if os.path.isdir(backend_src) and backend_src not in sys.path:
    sys.path.insert(0, backend_src)

