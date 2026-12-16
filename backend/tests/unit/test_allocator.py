"""gateway.util.allocator: jemalloc preload confinement and memory reporting."""

import sys

import pytest

from gateway.util import allocator

JE = "/usr/lib/x86_64-linux-gnu/libjemalloc.so.2"


def test_confine_removes_only_jemalloc_entry():
    env = {"LD_PRELOAD": f"/opt/libfoo.so {JE}:/opt/libbar.so"}
    removed = allocator.confine_preload(env)
    assert removed == [JE]
    assert env["LD_PRELOAD"] == "/opt/libfoo.so /opt/libbar.so"


def test_confine_drops_variable_when_jemalloc_was_the_only_entry():
    env = {"LD_PRELOAD": JE, "MALLOC_CONF": "background_thread:true"}
    assert allocator.confine_preload(env) == [JE]
    assert "LD_PRELOAD" not in env
    assert env["MALLOC_CONF"] == "background_thread:true"


@pytest.mark.parametrize("env", [{}, {"LD_PRELOAD": ""}, {"LD_PRELOAD": "/opt/libfoo.so"}])
def test_confine_leaves_other_environments_untouched(env):
    before = dict(env)
    assert allocator.confine_preload(env) == []
    assert env == before


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc maps format")
def test_loaded_allocator_reads_maps(tmp_path):
    maps = tmp_path / "maps"
    maps.write_text(f"7f00-7f10 r-xp 00000000 08:01 1 {JE}\n")
    assert allocator.loaded_allocator(str(maps)) == "jemalloc"
    maps.write_text("7f00-7f10 r-xp 00000000 08:01 1 /usr/lib/x86_64-linux-gnu/libc.so.6\n")
    assert allocator.loaded_allocator(str(maps)) == "glibc"
    assert allocator.loaded_allocator(str(tmp_path / "missing")) == "unknown"


def test_proc_status_parses_bytes_and_threads(tmp_path):
    status = tmp_path / "status"
    status.write_text("Name:\tpython\nVmRSS:\t  2048 kB\nRssAnon:\t 1024 kB\nVmSwap:\t 512 kB\nThreads:\t48\n")
    assert allocator._proc_status(str(status)) == {
        "rss_bytes": 2048 * 1024, "rss_anon_bytes": 1024 * 1024, "swap_bytes": 512 * 1024, "threads": 48,
    }
    assert allocator._proc_status(str(tmp_path / "missing")) == {}


def test_memory_snapshot_always_names_an_allocator():
    snap = allocator.memory_snapshot()
    assert snap["allocator"] in {"jemalloc", "glibc", "system", "unknown"}
    if snap["allocator"] != "jemalloc":
        assert "jemalloc" not in snap
