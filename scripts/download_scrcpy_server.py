"""Download pinned scrcpy-server binary and verify size/checksum."""

from __future__ import annotations

import hashlib
import json
import pathlib
import sys
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
MANIFEST_PATH = ROOT / "assets" / "scrcpy" / "manifest.json"


def sha256_file(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def main() -> int:
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    dest = MANIFEST_PATH.parent / manifest["asset_name"]

    if dest.exists() and dest.stat().st_size == manifest["expected_size_bytes"]:
        digest = sha256_file(dest)
        if manifest.get("sha256") and manifest["sha256"] != digest:
            print(f"ERROR: SHA256 mismatch for {dest}: {digest} != {manifest['sha256']}", file=sys.stderr)
            return 1
        print(f"OK: {dest} already present ({dest.stat().st_size} bytes, sha256={digest})")
        return 0

    url = manifest["download_url"]
    print(f"Downloading {url} -> {dest} ...")
    req = urllib.request.Request(url, headers={"User-Agent": "nexus-android-engine/0.1"})
    tmp = dest.with_suffix(".tmp")
    with urllib.request.urlopen(req, timeout=60) as resp, tmp.open("wb") as out:
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            out.write(chunk)

    size = tmp.stat().st_size
    if size != manifest["expected_size_bytes"]:
        tmp.unlink(missing_ok=True)
        print(f"ERROR: Size mismatch: got {size}, expected {manifest['expected_size_bytes']}", file=sys.stderr)
        return 1

    digest = sha256_file(tmp)
    if manifest.get("sha256") and manifest["sha256"] != digest:
        tmp.unlink(missing_ok=True)
        print(f"ERROR: SHA256 mismatch: {digest} != {manifest['sha256']}", file=sys.stderr)
        return 1

    tmp.replace(dest)
    print(f"DOWNLOADED: {dest} ({size} bytes, sha256={digest})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
