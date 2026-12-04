"""Verify pinned native distribution inputs without executing or downloading them."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import stat
import unicodedata
import zipfile

ROOT = Path(__file__).resolve().parents[1]
LOCK = ROOT / "assets/native/mihomo/manifest.json"
DISTRIBUTION = "assets/native/mihomo/distribution.json"
EXE_RELATIVE = "assets/native/mihomo/mihomo-windows-amd64-compatible.exe"
EXE_SHA256 = "8a8f434f4f37d75d871645f51e62eca042e4fd76da470cc81f4c4705eac44905"
EXE_SIZE = 61025792
UPSTREAM_EXE_SHA256 = "5a0231811a80b27477ebdee15684b41946d01afbd2114534e9a4b256125ca147"
ZIP_SHA256 = "cd6738d4648cc1a5f48049a1343b697ab510889d648f045c5c780fc1ab443a79"
SOURCE_SHA256 = "e3284a44f1052f1c454c90d418faa244516c2470bf232b455ea18fc4f5fa6028"
MATERIAL_SHA256 = "f2a433590bb6581308c137d31cda2cac599bde8dd5c530701da2ff9c07c64f8b"
MATERIAL_SIZE = 336198773
MATERIAL_FILENAME = "OmniGrab-native-sources-v0.26.0.zip"
RUNTIME_PATHS = frozenset((EXE_RELATIVE, "cozone/resources/resource-catalog.json",
    "cozone/resources/resource-catalog-extra.json",
    "cozone/resources/media_observer.js", "cozone/resources/mse_observer.js",
    "cozone/resources/platform-capabilities.json",
    "cozone/_vendor/SOURCES.json", "cozone/_vendor/Nayuki-LICENSE", "cozone/_vendor/PyYAML-LICENSE",
    "assets/native/mihomo/GPL-3.0-LICENSE", "assets/native/mihomo/THIRD-PARTY-NOTICES.txt",
    "assets/native/mihomo/notice-index.json", "assets/native/mihomo/dependency-lock.json",
    "assets/native/mihomo/README.md", "NOTICE", "LICENSE"))


def verify_file(path: Path, expected_sha256: str, expected_size: int | None = None) -> None:
    """Reject changed files, symlinks and Windows reparse points."""
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise ValueError(f"not an ordinary file: {path}")
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            size += len(chunk)
            if expected_size is not None and size > expected_size:
                raise ValueError(f"unexpected size: {path}")
            digest.update(chunk)
    if (expected_size is not None and size != expected_size) or digest.hexdigest() != expected_sha256:
        raise ValueError(f"size or SHA-256 mismatch: {path}")


def ordinary_relative(value: str) -> str:
    path = PurePosixPath(value)
    if not value or path.is_absolute() or path.as_posix() != value or any(p in (".", "..") for p in path.parts) or ":" in value or "\\" in value:
        raise ValueError("invalid relative material path")
    return value


def packaging_inputs(root: Path = ROOT) -> list[tuple[str, str]]:
    """The same checked runtime inventory is collected by full and lite builds."""
    metadata = json.loads((root / DISTRIBUTION).read_text(encoding="utf-8"))
    if metadata.get("schema") != 1 or metadata.get("functional_ready") is not True or metadata.get("distribution_ready") is not True:
        raise ValueError("native distribution has not completed functional/material gates")
    if metadata["executable"] != {"path": EXE_RELATIVE, "bytes": EXE_SIZE, "sha256": EXE_SHA256}:
        raise ValueError("unexpected native executable identity")
    companion = metadata["source_companion"]
    if (companion["filename"], companion["bytes"], companion["sha256"]) != (MATERIAL_FILENAME, MATERIAL_SIZE, MATERIAL_SHA256):
        raise ValueError("unexpected source companion identity")
    if set(metadata["runtime_files"]) != RUNTIME_PATHS:
        raise ValueError("incomplete native/runtime inventory")
    core_row = metadata["runtime_files"][EXE_RELATIVE]
    if (core_row["sha256"], core_row["bytes"]) != (EXE_SHA256, EXE_SIZE):
        raise ValueError("runtime inventory disagrees with pinned executable identity")
    result = []
    for relative, row in metadata["runtime_files"].items():
        source = root / ordinary_relative(relative)
        expected_destination = "licenses" if "/" not in relative else str(PurePosixPath(relative).parent)
        if row["destination"] != expected_destination:
            raise ValueError("runtime destination disagrees with packaged resource path")
        source.resolve().relative_to(root.resolve())
        verify_file(source, row["sha256"], row["bytes"])
        result.append((str(source), ordinary_relative(row["destination"])))
    vendor = root / "cozone/_vendor"
    pins = json.loads((vendor / "SOURCES.json").read_text(encoding="utf-8"))
    for name, digest in pins["files_sha256"].items():
        source = vendor / ordinary_relative(name)
        source.resolve().relative_to(vendor.resolve())
        verify_file(source, digest)
    result.append((str(root / DISTRIBUTION), "assets/native/mihomo"))
    return result


def is_pinned_runtime_binary(path: str | Path, root: Path = ROOT) -> bool:
    """One exact audited self-built asset, never a broad external-directory waiver."""
    candidate = Path(path)
    if str(candidate.absolute()).casefold() != str((root / EXE_RELATIVE).absolute()).casefold():
        return False
    verify_file(candidate, EXE_SHA256, EXE_SIZE)
    return True


def verify_materials(path: Path) -> dict:
    """Check the immutable companion and every declared archive member in place."""
    verify_file(path, MATERIAL_SHA256, MATERIAL_SIZE)
    with zipfile.ZipFile(path) as archive:
        members = {}
        normalized = set()
        for item in archive.infolist():
            ordinary_relative(item.filename)
            key = unicodedata.normalize("NFC", item.filename).casefold()
            if item.is_dir() or key in normalized or stat.S_ISLNK(item.external_attr >> 16):
                raise ValueError("duplicate or non-file companion member")
            normalized.add(key)
            members[item.filename] = item
        manifest = json.loads(archive.read("MANIFEST.json"))
        rows = manifest["files"]
        if len(rows) != 647 or len({r["path"] for r in rows}) != 647 or set(members) != {r["path"] for r in rows} | {"MANIFEST.json"}:
            raise ValueError("incomplete companion inventory")
        for row in rows:
            digest = hashlib.sha256()
            total = 0
            with archive.open(members[row["path"]]) as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    total += len(chunk)
                    digest.update(chunk)
            if digest.hexdigest() != row["sha256"] or total != row["bytes"]:
                raise ValueError(f"changed companion member: {row['path']}")
        notices = json.loads(archive.read("notices/notice-index.json"))
        if len(notices) != 159:
            raise ValueError("incomplete third-party notice index")
        for row in notices:
            data = archive.read(row["copy"])
            if len(data) != row["bytes"] or hashlib.sha256(data).hexdigest() != row["sha256"]:
                raise ValueError("notice copy mismatch")
    return {"members": len(members), "payload_members": len(rows), "notice_files": len(notices)}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--executable", type=Path)
    parser.add_argument("--upstream-reference", action="store_true", help="Check the separate historical official binary")
    parser.add_argument("--archive", type=Path, help="Historical official release ZIP; requires --upstream-reference")
    parser.add_argument("--source", type=Path)
    parser.add_argument("--source-materials", type=Path)
    parser.add_argument("--packaging", action="store_true")
    args = parser.parse_args()
    if args.upstream_reference:
        if args.executable is None:
            parser.error("--upstream-reference requires an explicit --executable")
        verify_file(args.executable, UPSTREAM_EXE_SHA256, 61192704)
    else:
        verify_file(args.executable or ROOT / EXE_RELATIVE, EXE_SHA256, EXE_SIZE)
    if args.archive:
        if not args.upstream_reference:
            parser.error("--archive requires --upstream-reference")
        verify_file(args.archive, ZIP_SHA256, 22417383)
    if args.source:
        verify_file(args.source, SOURCE_SHA256)
    if args.source_materials:
        print(json.dumps(verify_materials(args.source_materials), sort_keys=True))
    if args.packaging:
        print(f"Verified {len(packaging_inputs())} runtime packaging inputs")
    print("Verified pinned bytes only; functional evidence is recorded separately.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
