"""The Python client library as installable archives, served at ``/v2/client/python/``.

Apps lock the archive's URL and SHA-256 (uv, pip-tools), so one version must always be the same bytes:
- an archive is built deterministically from ``clients/python``: files in sorted order, a fixed timestamp and owner,
  LF line endings (the deploy copies a Windows working tree), and a gzip header without a time;
- each released version is committed as ``clients/python/releases/search_gateway_client-<version>.tar.gz`` and served
  from that file, so a version's bytes never change and older versions stay installable after the gateway moves on.
``scripts/release_client.py`` writes the current version's release archive; a test fails when it is missing or no
longer matches the source.
"""
import gzip
import io
import os
import re
import tarfile
from pathlib import Path
from typing import Dict, List, Optional, Tuple

NAME = "search_gateway_client"
RELEASES = "releases"
ARCHIVE_RE = re.compile(rf"^{NAME}-(\d+\.\d+\.\d+)\.tar\.gz$")
MTIME = 1767225600       # 2026-01-01T00:00:00Z: a fixed time for every entry (pip extracts the files with it)

_BUILT: Optional[Tuple[str, bytes]] = None


def client_root() -> Path:
    return Path(os.environ.get("V2_CLIENT_DIR") or Path(__file__).resolve().parents[4] / "clients" / "python")


def source_version(root: Optional[Path] = None) -> str:
    """The version ``clients/python`` declares."""
    version_file = (root or client_root()) / NAME / "_version.py"
    if not version_file.is_file():
        raise FileNotFoundError(str(version_file))
    m = re.search(r'__version__\s*=\s*"([^"]+)"', version_file.read_text(encoding="utf-8"))
    if not m:
        raise ValueError(f"no __version__ in {version_file}")
    return m.group(1)


def _files(root: Path) -> List[Path]:
    out = []
    for path in sorted(root.rglob("*"), key=lambda p: p.relative_to(root).as_posix()):
        rel = path.relative_to(root)
        if path.is_dir() or "__pycache__" in rel.parts or path.suffix in (".pyc", ".pyo") \
                or rel.parts[0] in ("build", "dist", RELEASES) or rel.parts[0].endswith(".egg-info"):
            continue
        out.append(path)
    return out


def build(root: Optional[Path] = None) -> Tuple[str, bytes]:
    """(version, archive bytes) of ``clients/python`` as an sdist-style archive pip installs from a URL. The same
    source gives the same bytes on any machine."""
    root = root or client_root()
    version = source_version(root)
    top = f"{NAME}-{version}"
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for path in _files(root):
            data = path.read_bytes()
            if b"\0" not in data:
                data = data.replace(b"\r\n", b"\n")
            info = tarfile.TarInfo(f"{top}/{path.relative_to(root).as_posix()}")
            info.size, info.mtime, info.mode = len(data), MTIME, 0o644
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            tar.addfile(info, io.BytesIO(data))
    out = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=out, mtime=0) as gz:
        gz.write(raw.getvalue())
    return version, out.getvalue()


def releases(root: Optional[Path] = None) -> Dict[str, Path]:
    """The committed release archives, by version."""
    folder = (root or client_root()) / RELEASES
    found: Dict[str, Path] = {}
    if folder.is_dir():
        for path in folder.iterdir():
            m = ARCHIVE_RE.match(path.name)
            if m:
                found[m.group(1)] = path
    return found


def current() -> Tuple[str, bytes]:
    """The current version's archive: its committed release, else the build of the source. Read once per process."""
    global _BUILT
    if _BUILT is None:
        version = source_version()
        release = releases().get(version)
        _BUILT = (version, release.read_bytes()) if release else build()
    return _BUILT


def archive(version: str) -> Optional[bytes]:
    """A version's archive: its committed release, or the current source's when it is that version."""
    release = releases().get(version)
    if release is not None:
        return release.read_bytes()
    cur_version, data = current()
    return data if version == cur_version else None


def reset() -> None:
    global _BUILT
    _BUILT = None
