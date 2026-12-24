"""Build the Termux ARM64 release tarball (`dist/nexus-android-termux-v<version>.tar.gz`).

Includes a clean top-level `nexus-android-termux/` root folder inside the archive so
`tar -xzf nexus-android-termux-vX.Y.Z.tar.gz && cd nexus-android-termux` works directly.
"""

from __future__ import annotations

import hashlib
import json
import pathlib
import sys
import tarfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from nexus_engine import __version__  # noqa: E402

DIST_DIR = ROOT / "dist"
ARCHIVE_PREFIX = "nexus-android-termux"

INCLUDE = [
    "LICENSE",
    "README.md",
    "pyproject.toml",
    "package.json",
    "install.sh",
    "nexus_engine",
    "dashboard",
    "assets/scrcpy/manifest.json",
    "assets/scrcpy/scrcpy-server-v5.1",
    "scripts/download_scrcpy_server.py",
    "scripts/nexus-up.mjs",
    "docs",
]


def _iter_files() -> list[pathlib.Path]:
    files: list[pathlib.Path] = []
    for item in INCLUDE:
        p = ROOT / item
        if not p.exists():
            continue
        if p.is_file():
            files.append(p)
        else:
            for sub in sorted(p.rglob("*")):
                if sub.is_file() and "__pycache__" not in sub.parts and not sub.name.endswith(".pyc"):
                    files.append(sub)
    return files


def _sha256(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def main() -> int:
    DIST_DIR.mkdir(parents=True, exist_ok=True)
    archive = DIST_DIR / f"{ARCHIVE_PREFIX}-v{__version__}.tar.gz"
    files = _iter_files()
    with tarfile.open(archive, "w:gz") as tf:
        for f in files:
            tf.add(f, arcname=f"{ARCHIVE_PREFIX}/{f.relative_to(ROOT)}")

    digest = _sha256(archive)
    (DIST_DIR / "SHA256SUMS.txt").write_text(f"{digest}  {archive.name}\n", encoding="utf-8")
    meta = {
        "project": ARCHIVE_PREFIX,
        "version": __version__,
        "archive": archive.name,
        "size_bytes": archive.stat().st_size,
        "file_count": len(files),
        "sha256": digest,
        "runtime": "Termux ARM64 (Python 3.11+ & Node.js 20+ + FFmpeg + android-tools)",
    }
    (DIST_DIR / "release-manifest.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(meta, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
