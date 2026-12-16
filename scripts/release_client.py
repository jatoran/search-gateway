"""Write the Python client library's release archive for its current version.

    python scripts/release_client.py

The archive goes to clients/python/releases/search_gateway_client-<version>.tar.gz; commit it with the version bump.
The gateway serves it at /v2/client/python/search_gateway_client-<version>.tar.gz, always the same bytes, so apps'
locks keep their hash. A released version is never rewritten: if the source changed since its release, this fails
and the version must be bumped (clients/python/search_gateway_client/_version.py).
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("LOG_LEVEL", "WARNING")
sys.path.insert(0, str(ROOT / "backend" / "src"))

from gateway.v2 import client_dist  # noqa: E402


def main() -> int:
    root = ROOT / "clients" / "python"
    version, data = client_dist.build(root)
    target = root / client_dist.RELEASES / f"{client_dist.NAME}-{version}.tar.gz"
    if target.exists():
        if target.read_bytes() == data:
            print(f"{target.name} is already released and matches the source")
            return 0
        print(f"{target.name} is released and the source has changed since: bump the version in "
              f"clients/python/{client_dist.NAME}/_version.py, then run this again", file=sys.stderr)
        return 1
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    print(f"wrote {target} ({len(data)} bytes); commit it with the version")
    return 0


if __name__ == "__main__":
    sys.exit(main())
