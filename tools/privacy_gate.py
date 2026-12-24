"""Refuse a tree, ZIP, or frozen EXE that names this machine's owner.

The words come from a file OUTSIDE the repository (one per line, default %USERPROFILE%/.cozone-private-words.txt,
override: COZONE_PRIVATE_WORDS) plus the current account name, so that the repository never holds them.
python tools/privacy_gate.py [--tree DIR] [--zip FILE ...] [--exe FILE ...] [--author] [--windows-only-root DIR]
"""
from __future__ import annotations

import argparse
import io
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Sequence
import zipfile
import zlib

SKIP = {".git", "__pycache__", ".pytest_cache", ".ruff_cache"}
_MACOS_WORKFLOW_RE = re.compile(r"build_macos\.sh|COZONE-macos-|SHA256SUMS-macos|runs-on\s*:\s*[^\r\n#]*macos", re.IGNORECASE)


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


def scan_exe(path: Path, needles) -> list[str]:
    """Scan a standalone Windows executable (raw bytes + embedded compressed PYZ streams)."""
    body = path.read_bytes()
    if hit(path.name.encode("utf-8") + b"\n" + body, needles):
        return [path.name]
    if any(hit(part, needles) for part in pyz_parts(body)):
        return [f"{path.name}!PYZ"]
    return []


def scan_tree(root: Path, needles) -> list[str]:
    bad = []
    for folder, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in SKIP]
        for name in files:
            p = Path(folder) / name
            if p.name == ".git":
                continue
            body = p.read_bytes()
            rel = p.relative_to(root).as_posix()
            if hit(name.encode("utf-8") + b"\n" + body, needles):
                bad.append(rel)
            elif name.lower() == "cozone.exe" and any(hit(part, needles) for part in pyz_parts(body)):
                bad.append(f"{rel}!PYZ")
    return bad


def scan_windows_only_workflows(repo_root: Path) -> list[str]:
    """Return violations if ``.github/workflows`` contains any macOS build workflow or runner."""
    wf_dir = Path(repo_root).resolve() / ".github" / "workflows"
    if not wf_dir.is_dir():
        return []
    hits: list[str] = []
    for wf in sorted(wf_dir.glob("*.y*ml")):
        if not wf.is_file():
            continue
        rel = wf.relative_to(Path(repo_root).resolve()).as_posix()
        if "macos" in wf.name.lower():
            hits.append(f"{rel}: macOS workflow file forbidden")
            continue
        text = wf.read_text(encoding="utf-8", errors="replace")
        if _MACOS_WORKFLOW_RE.search(text):
            hits.append(f"{rel}: macOS runner/artifact reference forbidden")
    return hits


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tree", type=Path)
    ap.add_argument("--zip", type=Path, action="append", default=[])
    ap.add_argument("--exe", type=Path, action="append", default=[])
    ap.add_argument("--author", action="store_true")
    ap.add_argument("--windows-only-root", type=Path, default=None)
    a = ap.parse_args(argv)
    needles = words()
    if not needles:
        print("privacy gate: no words to look for", file=sys.stderr)
        return 2
    bad = scan_tree(a.tree, needles) if a.tree else []
    for z in a.zip:
        bad += scan_zip(z.read_bytes(), z.name, needles)
    for exe in a.exe:
        bad += scan_exe(exe, needles)
    if a.windows_only_root:
        bad += scan_windows_only_workflows(a.windows_only_root)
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
