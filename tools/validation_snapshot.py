"""Record exactly which repository files and installed locked versions a validation used."""
from __future__ import annotations

import argparse
import hashlib
import importlib.metadata as metadata
import json
import platform
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def snapshot() -> dict:
    files = {}
    for folder in ("cozone", "tests", "tools", "examples"):
        for path in sorted((ROOT / folder).rglob("*")):
            if path.is_file() and "__pycache__" not in path.parts and path.suffix in {".py", ".json", ".b64"}:
                files[path.relative_to(ROOT).as_posix()] = digest(path)
    for path in sorted(ROOT.iterdir()):
        if path.is_file() and (path.suffix in {".ps1", ".ini", ".spec"} or path.name.startswith("requirements")):
            files[path.name] = digest(path)
    dependencies = {}
    for name in ("requirements.lock.txt", "requirements.native.lock.txt"):
        for line in (ROOT / name).read_text("utf-8-sig").splitlines():
            if match := re.match(r"\s*([A-Za-z0-9_.-]+)==([^\s;]+)", line):
                package, expected = match.groups()
                try:
                    installed = metadata.version(package)
                except metadata.PackageNotFoundError:
                    installed = None
                dependencies[package] = {"required": expected, "installed": installed}
    return {"schema": 1, "at": datetime.now(timezone.utc).isoformat(), "python": platform.python_version(),
            "head": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
            "files": files, "dependencies": dependencies}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--compare", type=Path)
    args = parser.parse_args()
    result = snapshot()
    changed = []
    if args.compare:
        before = json.loads(args.compare.read_text("utf-8"))
        changed = [p for p in sorted(before["files"].keys() | result["files"].keys())
                   if before["files"].get(p) != result["files"].get(p)]
        result["changed_since"] = {"snapshot": str(args.compare), "files": changed}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", "utf-8")
    print(json.dumps({"files": len(result["files"]), "changed": changed, "output": str(args.output)},
                     ensure_ascii=False))
    return bool(changed)


if __name__ == "__main__":
    raise SystemExit(main())
