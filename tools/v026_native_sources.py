"""Acquire and verify Go module source archives identified by static REA evidence.

Run with Python -I from a trusted directory, never from an acquired source tree.
Only proxy.golang.org is contacted. No downloaded code or executable is run.
"""
from __future__ import annotations

import argparse
import base64
import concurrent.futures
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import threading
import time
import urllib.parse
import urllib.request
import zipfile

BINARY_SHA = "5a0231811a80b27477ebdee15684b41946d01afbd2114534e9a4b256125ca147"
EVIDENCE_ID = "ev_283582e67fcdf1b4ad16491aff9795948f780dc766b7f19490e0d85496d75b40"
MAX_PACKAGE = 64 * 1024 * 1024
MAX_TOTAL = 512 * 1024 * 1024
MAX_EXPANDED = 256 * 1024 * 1024
LICENSE_NAME = re.compile(r"^(?:licen[cs]e|copying|notice|third[-_ ]party|copyright|authors)(?:[._-].*)?$", re.I)


def escape(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9._~+\-/]+", value) or ".." in value:
        raise ValueError("unsupported module path or version")
    return "".join("!" + c.lower() if "A" <= c <= "Z" else c for c in value)


def dependencies(text: str) -> list[dict]:
    result = []
    for line in text.splitlines():
        parts = line.split("\t")
        if parts[0] == "dep" and len(parts) >= 3:
            result.append({"declared_path": parts[1], "declared_version": parts[2],
                           "path": parts[1], "version": parts[2], "h1": parts[3] if len(parts) >= 4 else ""})
        elif parts[0] == "=>" and len(parts) >= 4 and result:
            result[-1].update(path=parts[1], version=parts[2], h1=parts[3], replaced=True)
    if not result or any(not d["h1"].startswith("h1:") for d in result):
        raise ValueError("missing module sum")
    return result


def verify_zip(path: Path, module: str, version: str) -> tuple[str, list[dict]]:
    prefix = module + "@" + version + "/"
    rows = []
    notices = []
    total = 0
    with zipfile.ZipFile(path) as archive:
        seen = set()
        for info in archive.infolist():
            if info.is_dir():
                continue
            name = info.filename
            relative = name[len(prefix):] if name.startswith(prefix) else ""
            parts = PurePosixPath(relative).parts
            mode = info.external_attr >> 16
            if not relative or any(p in (".", "..") for p in parts) or "\\" in name or name in seen or (mode & 0o170000) == 0o120000:
                raise ValueError("invalid zip entry")
            seen.add(name)
            total += info.file_size
            if total > MAX_EXPANDED:
                raise ValueError("expanded source exceeds limit")
            h = hashlib.sha256()
            with archive.open(info) as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    h.update(chunk)
            digest = h.hexdigest()
            rows.append((name, digest))
            if LICENSE_NAME.match(parts[-1]):
                notices.append({"path": relative, "sha256": digest, "size": info.file_size})
    if not rows:
        raise ValueError("empty zip")
    data = "".join(f"{digest}  {name}\n" for name, digest in sorted(rows)).encode()
    return "h1:" + base64.b64encode(hashlib.sha256(data).digest()).decode(), notices


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence", type=Path, required=True, help="REA exported evidence bundle")
    parser.add_argument("--output", type=Path, required=True, help="New, absent output directory")
    args = parser.parse_args()
    evidence = json.loads(args.evidence.read_text(encoding="utf-8"))
    records = [r for r in evidence["records"] if r["evidence_id"] == EVIDENCE_ID and r["normalized_result"]["artifact"]["sha256"] == BINARY_SHA]
    if len(records) != 1:
        raise ValueError("expected exact REA binary observation")
    info = records[0]["normalized_result"]["build_info"]
    modules = dependencies(info["module_text"])
    args.output.mkdir(exist_ok=False)
    counter = {"bytes": 0}
    guard = threading.Lock()

    def acquire(item: tuple[int, dict]) -> dict:
        index, dependency = item
        result = dict(dependency)
        directory = args.output / f"v026-mod-{index:03d}"
        directory.mkdir()
        target = directory / "source.zip"
        url = "https://proxy.golang.org/" + escape(dependency["path"]) + "/@v/" + escape(dependency["version"]) + ".zip"
        result["url"] = url
        result["directory"] = directory.name
        try:
            start = time.monotonic()
            req = urllib.request.Request(url, headers={"User-Agent": "COZONE-source-audit/0.26"})
            with urllib.request.urlopen(req, timeout=30) as response, target.open("xb") as out:
                if urllib.parse.urlparse(response.geturl()).scheme != "https":
                    raise ValueError("insecure redirect")
                size = 0
                while True:
                    if time.monotonic() - start > 30:
                        raise TimeoutError("30 second download deadline")
                    chunk = response.read(65536)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > MAX_PACKAGE:
                        raise ValueError("compressed package exceeds 64 MiB")
                    with guard:
                        counter["bytes"] += len(chunk)
                        if counter["bytes"] > MAX_TOTAL:
                            raise ValueError("aggregate 512 MiB limit reached")
                    out.write(chunk)
            actual, notices = verify_zip(target, dependency["path"], dependency["version"])
            if actual != dependency["h1"]:
                raise ValueError("Go module h1 mismatch")
            result.update(status="verified", zip_sha256=hashlib.sha256(target.read_bytes()).hexdigest(),
                          bytes=target.stat().st_size, notices=notices)
        except Exception as exc:
            result.update(status="missing", error=f"{type(exc).__name__}: {exc}")
            if target.exists():
                target.unlink()
        return result

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(acquire, enumerate(modules)))
    build = [line for line in info["module_text"].splitlines() if line.startswith(("path\t", "mod\t", "build\t"))]
    manifest = {"schema": 1, "artifact_sha256": BINARY_SHA, "evidence_id": EVIDENCE_ID,
                "go_version": info["go_version"], "build_info": build, "modules": results,
                "limits": {"total_bytes": MAX_TOTAL, "package_bytes": MAX_PACKAGE, "workers": 4, "deadline_seconds": 30},
                "limitations": ["Source zips preserve notices in place; notice inventories do not establish license obligations.",
                                "The root binary is marked dirty; tagged root source may differ from the exact build.",
                                "External build tools, generated inputs, and dependency licensing closure are not established."]}
    (args.output / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    verified = sum(x["status"] == "verified" for x in results)
    print(f"Verified {verified}/{len(results)} modules; {counter['bytes']} downloaded bytes; manifest: {args.output / 'manifest.json'}")
    return 0 if verified == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
