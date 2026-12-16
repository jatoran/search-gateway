"""Process memory allocator: confine the preloaded jemalloc to the gateway process, report memory.

Why jemalloc: the gateway parses pages, PDFs and documents in ``asyncio.to_thread`` workers
(lxml, trafilatura, readability, PyMuPDF), which allocate large, short-lived blocks with
``malloc``. glibc malloc gives each worker thread its own arena, and after the first large
block is freed its dynamic mmap and trim thresholds ratchet to their maxima (32 MB and 64 MB),
so a thread arena is never trimmed again and keeps the high-water mark of the biggest job that
thread ever ran. Measured in production on 2026-11-07, after 2.7 days of uptime: 3.7 GB of
anonymous memory, about 300 MB of it live; 52 thread arenas held 2.6 GB for 41 MB of live
allocations. jemalloc returns freed pages to the kernel on a timer (``dirty_decay_ms``, with a
background purge thread), so resident memory follows live memory.

The image starts uvicorn with ``LD_PRELOAD`` naming libjemalloc (Dockerfile ``CMD``).
:func:`confine_preload` removes that entry from this process's environment at import, before
any subprocess starts, so Playwright's node driver, Chromium, gallery-dl and curl keep their
own allocators. Chromium ships its own ``malloc`` (PartitionAlloc), and a second allocator
interposed in one process can split a ``malloc``/``free`` pair across the two.

Invariant: the gateway runs as a single uvicorn worker. A worker spawned by
``uvicorn --workers N`` would start without ``LD_PRELOAD`` and run on glibc.
"""

from __future__ import annotations

import asyncio
import ctypes
import logging
import os
import sys
from typing import Any, Dict, List, MutableMapping, Optional

log = logging.getLogger("gateway.memory")

JEMALLOC_MARKER = "libjemalloc"
MEMORY_LOG_INTERVAL_SEC = int(os.environ.get("MEMORY_LOG_INTERVAL_SEC", "900"))

# jemalloc counters (bytes), see jemalloc(3) "stats.*":
#   allocated - live allocations; active - pages holding them; resident - physically resident
#   allocator memory incl. metadata and not-yet-purged dirty pages; mapped - mapped extents;
#   retained - virtual memory kept for reuse but already returned to the kernel (not resident).
_JEMALLOC_SIZE_STATS = ("allocated", "active", "resident", "mapped", "retained", "metadata")

_confined: List[str] = []
_mallctl = None
_mallctl_checked = False


def confine_preload(environ: Optional[MutableMapping[str, str]] = None) -> List[str]:
    """Drop the jemalloc entry from ``LD_PRELOAD`` so child processes do not inherit it.

    The library stays loaded in this process: the dynamic linker loaded it at exec time.
    Other ``LD_PRELOAD`` entries are kept. Returns the removed entries.
    """
    env = os.environ if environ is None else environ
    value = env.get("LD_PRELOAD")
    if not value:
        return []
    entries = value.replace(":", " ").split()
    removed = [e for e in entries if JEMALLOC_MARKER in e]
    if not removed:
        return []
    kept = [e for e in entries if JEMALLOC_MARKER not in e]
    if kept:
        env["LD_PRELOAD"] = " ".join(kept)
    else:
        env.pop("LD_PRELOAD", None)
    if environ is None:
        _confined[:] = removed
    return removed


def loaded_allocator(maps_path: str = "/proc/self/maps") -> str:
    """``jemalloc`` when libjemalloc is mapped into this process, else ``glibc`` (Linux) or ``system``."""
    if not sys.platform.startswith("linux"):
        return "system"
    try:
        with open(maps_path, encoding="ascii", errors="replace") as fh:
            for line in fh:
                if JEMALLOC_MARKER in line:
                    return "jemalloc"
    except OSError:
        return "unknown"
    return "glibc"


def _get_mallctl():
    """jemalloc's ``mallctl`` from the global symbol scope, or None when jemalloc is not loaded."""
    global _mallctl, _mallctl_checked
    if _mallctl_checked:
        return _mallctl
    _mallctl_checked = True
    if loaded_allocator() != "jemalloc":
        return None
    try:
        fn = ctypes.CDLL(None).mallctl
    except (OSError, AttributeError) as e:
        log.warning("jemalloc is mapped but mallctl is not resolvable: %r", e)
        return None
    fn.restype = ctypes.c_int
    _mallctl = fn
    return fn


def _read_ctl(fn, name: str, ctype):
    val = ctype()
    size = ctypes.c_size_t(ctypes.sizeof(val))
    rc = fn(ctypes.c_char_p(name.encode()), ctypes.byref(val), ctypes.byref(size), None, ctypes.c_size_t(0))
    return val.value if rc == 0 else None


def jemalloc_stats() -> Optional[Dict[str, Any]]:
    """Fresh jemalloc counters and settings, or None when jemalloc is not the allocator."""
    fn = _get_mallctl()
    if fn is None:
        return None
    epoch = ctypes.c_uint64(1)
    fn(ctypes.c_char_p(b"epoch"), None, None, ctypes.byref(epoch), ctypes.c_size_t(ctypes.sizeof(epoch)))
    out: Dict[str, Any] = {}
    for key in _JEMALLOC_SIZE_STATS:
        v = _read_ctl(fn, f"stats.{key}", ctypes.c_size_t)
        if v is not None:
            out[f"{key}_bytes"] = v
    version = _read_ctl(fn, "version", ctypes.c_char_p)
    if version:
        out["version"] = version.decode(errors="replace")
    narenas = _read_ctl(fn, "arenas.narenas", ctypes.c_uint)
    if narenas is not None:
        out["narenas"] = narenas
    bg = _read_ctl(fn, "background_thread", ctypes.c_bool)
    if bg is not None:
        out["background_thread"] = bg
    decay = _read_ctl(fn, "opt.dirty_decay_ms", ctypes.c_ssize_t)
    if decay is not None:
        out["dirty_decay_ms"] = decay
    return out


def _proc_status(path: str = "/proc/self/status") -> Dict[str, int]:
    fields = {"VmRSS": "rss_bytes", "RssAnon": "rss_anon_bytes", "VmSwap": "swap_bytes", "Threads": "threads"}
    out: Dict[str, int] = {}
    try:
        with open(path, encoding="ascii", errors="replace") as fh:
            for line in fh:
                key, _, rest = line.partition(":")
                if key in fields:
                    parts = rest.split()
                    if parts:
                        n = int(parts[0])
                        out[fields[key]] = n * 1024 if key != "Threads" else n
    except (OSError, ValueError):
        pass
    return out


def memory_snapshot() -> Dict[str, Any]:
    """Resident/swapped process memory, thread count, the allocator, and jemalloc counters when loaded.

    ``jemalloc.allocated_bytes`` is live memory; RSS well above it means pages not yet purged
    (or memory outside malloc, such as Python's own arenas and thread stacks).
    """
    snap: Dict[str, Any] = {"allocator": loaded_allocator()}
    snap.update(_proc_status())
    if _confined:
        snap["preload_confined"] = list(_confined)
    if os.environ.get("MALLOC_CONF"):
        snap["malloc_conf"] = os.environ["MALLOC_CONF"]
    try:
        stats = jemalloc_stats()
    except Exception as e:  # never let a diagnostics read break a caller
        log.warning("jemalloc stats read failed: %r", e)
        stats = None
    if stats is not None:
        snap["jemalloc"] = stats
    return snap


def log_startup() -> None:
    """One line naming the allocator in effect, so a lost preload is visible in the container log."""
    snap = memory_snapshot()
    if sys.platform.startswith("linux") and snap["allocator"] != "jemalloc":
        log.warning("memory allocator is %s, not jemalloc: thread arenas will retain freed memory",
                    snap["allocator"], extra={"extra_fields": {"event": "allocator", **snap}})
    else:
        log.info("memory allocator: %s", snap["allocator"], extra={"extra_fields": {"event": "allocator", **snap}})


async def memory_log_loop(interval_sec: int = MEMORY_LOG_INTERVAL_SEC) -> None:
    """Log a memory snapshot every ``interval_sec`` so growth can be read back from the container log."""
    while True:
        await asyncio.sleep(interval_sec)
        try:
            snap = memory_snapshot()
            log.info("memory", extra={"extra_fields": {"event": "memory", **snap}})
        except Exception as e:
            log.warning("memory snapshot failed: %r", e)
