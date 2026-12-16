import sys
import asyncio

# First, before anything can spawn a subprocess: keep the preloaded jemalloc out of child
# processes (Playwright's node driver, Chromium, gallery-dl). See gateway/util/allocator.py.
from gateway.util.allocator import confine_preload

confine_preload()

from gateway.routers.api import create_app  # noqa: E402

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

app = create_app()

