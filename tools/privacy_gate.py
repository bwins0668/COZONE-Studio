"""Refuse a tree or ZIP that names this machine's owner.

The words come from a file OUTSIDE the repository (one per line, default %USERPROFILE%/.cozone-private-words.txt,
override: COZONE_PRIVATE_WORDS) plus the current account name, so that the repository never holds them.
python tools/privacy_gate.py [--tree DIR] [--zip FILE ...] [--author]
"""
from __future__ import annotations

import argparse
import io
import os
from pathlib import Path
import subprocess
import sys
import zipfile
import zlib

SKIP = {".git", "__pycache__", ".pytest_cache", ".ruff_cache"}


def words() -> list[bytes]:
    path = Path(os.environ.get("COZONE_PRIVATE_WORDS") or Path.home() / ".cozone-private-words.txt")
    found = {w.strip() for w in path.read_text("utf-8").splitlines()} if path.is_file() else set()
    found.add(os.environ.get("USERNAME", ""))
    return sorted({w.lower().encode("utf-8") for w in found if len(w) >= 4})


def hit(data: bytes, needles: list[bytes]) -> bool:
    low = data.lower()
    return any(n in low or n.decode().encode("utf-16-le") in low for n in needles)


def pyz_parts(data: bytes):
    """Decompress every zlib stream of a PyInstaller archive: module bytes are stored compressed."""
    at = data.find(b"\x78\xda")
    while at >= 0:
        try:
            yield zlib.decompressobj().decompress(data[at:], 32 << 20)
        except zlib.error:
            pass
        at = data.find(b"\x78\xda", at + 2)


def scan_zip(data: bytes, label: str, needles) -> list[str]:
    bad = []
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        for name in z.namelist():
            body = z.read(name)
            if name.lower().endswith(".zip"):
                bad += scan_zip(body, f"{label}!{name}", needles)
            elif hit(name.encode("utf-8") + b"\n" + body, needles):
                bad.append(f"{label}!{name}")
            elif name.lower().endswith("cozone.exe") and any(hit(part, needles) for part in pyz_parts(body)):
                bad.append(f"{label}!{name}!PYZ")
    return bad


def scan_tree(root: Path, needles) -> list[str]:
    bad = []
    for folder, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in SKIP]
        for name in files:
            p = Path(folder) / name
            if p.name != ".git" and hit(name.encode("utf-8") + b"\n" + p.read_bytes(), needles):
                bad.append(p.relative_to(root).as_posix())
    return bad


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tree", type=Path)
    ap.add_argument("--zip", type=Path, action="append", default=[])
    ap.add_argument("--author", action="store_true")
    a = ap.parse_args()
    needles = words()
    if not needles:
        print("privacy gate: no words to look for", file=sys.stderr)
        return 2
    bad = scan_tree(a.tree, needles) if a.tree else []
    for z in a.zip:
        bad += scan_zip(z.read_bytes(), z.name, needles)
    if a.author:
        mail = subprocess.run(["git", "config", "user.email"], capture_output=True, text=True).stdout.strip()
        if not mail.endswith("@users.noreply.github.com"):
            bad.append("git user.email is not a noreply address")
    for line in bad[:50]:
        print("privacy gate:", line.encode("ascii", "backslashreplace").decode(), file=sys.stderr)
    print(f"privacy gate: {len(bad)} hits")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
