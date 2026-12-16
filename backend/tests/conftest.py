import os
import sys
import tempfile
import uuid
import atexit

# Ensure backend/src is on sys.path for test imports
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
SRC = os.path.join(ROOT, 'src')
if SRC not in sys.path:
    sys.path.insert(0, SRC)

# Use an isolated SQLite DB per test run to avoid stale cache/usage affecting tests
if not os.environ.get("GATEWAY_DB_PATH"):
    _test_db = os.path.join(tempfile.gettempdir(), f"sg-test-{os.getpid()}-{uuid.uuid4().hex}.db")
    os.environ["GATEWAY_DB_PATH"] = _test_db
    def _cleanup():
        try:
            if os.path.exists(_test_db):
                os.remove(_test_db)
        except Exception:
            pass
    atexit.register(_cleanup)
