import os
import sys
import asyncio

from dotenv import load_dotenv

# Ensure backend/src is on sys.path for reloader child processes
ROOT = os.path.dirname(__file__)
SRC = os.path.join(ROOT, "backend", "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

# Before the app is imported: it reads API_KEYS, GATEWAY_DB_PATH and others once, at import.
load_dotenv(os.path.join(ROOT, ".env"))

from gateway.app import app  # noqa: E402

if __name__ == "__main__":
    import uvicorn
    # Ensure policy is set if run directly
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
        
    uvicorn.run("app_server:app", host="0.0.0.0", port=7083, reload=True, env_file=".env")

