"""User-data zero-touch baseline snapshot and integrity verifier for COZONE release verification.

Subcommands:
- ``snapshot --out <baseline.json> [--roots <label=path> ...]``
- ``verify --baseline <baseline.json> [--report <audit.json>]``

Strictly read-only on monitored directories: streams raw bytes in chunks for SHA-256
hashing only, never decodes user files as text, and never prints or logs file contents.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Sequence

SCHEMA_VERSION = 1
_CHUNK_BYTES = 1024 * 1024


class UserDataGuardError(RuntimeError):
    """Raised when CLI arguments or baseline inputs are malformed."""


def default_roots() -> list[tuple[str, Path]]:
    """Return the 4 standard COZONE / OmniGrab user-data roots from the environment."""
    appdata_raw = os.environ.get("APPDATA", "").strip()
    local_raw = os.environ.get("LOCALAPPDATA", "").strip()
    appdata = Path(appdata_raw) if appdata_raw else (Path.home() / "AppData" / "Roaming")
    local = Path(local_raw) if local_raw else (Path.home() / "AppData" / "Local")
    return [
        ("appdata_cozone", appdata / "COZONE"),
        ("localappdata_cozone", local / "COZONE"),
        ("appdata_omnigrab", appdata / "OmniGrab"),
        ("localappdata_omnigrab", local / "OmniGrab"),
    ]


def parse_roots_arg(raw_items: Sequence[str] | None) -> list[tuple[str, Path]]:
    """Parse ``label=path`` root specifications into ``[(label, Path), ...]``."""
    if not raw_items:
        return default_roots()
    out: list[tuple[str, Path]] = []
    seen_labels: set[str] = set()
    for spec in raw_items:
        text = str(spec or "").strip()
        if "=" not in text:
            raise UserDataGuardError(f"无效的 --roots 参数（需为 label=path）: {spec!r}")
        label, path_str = text.split("=", 1)
        label = label.strip()
        path_str = path_str.strip()
        if not label or not path_str:
            raise UserDataGuardError(f"无效的 --roots 参数（label 或 path 为空）: {spec!r}")
        if label in seen_labels:
            raise UserDataGuardError(f"重复的 --roots 标签: {label!r}")
        seen_labels.add(label)
        out.append((label, Path(path_str)))
    return out


def stream_sha256(path: Path) -> str:
    """Stream binary chunks from ``path`` and return its lowercase SHA-256 hex digest."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(_CHUNK_BYTES)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest().lower()


def _write_json_atomic(out_path: Path, payload: dict[str, object]) -> None:
    target = out_path.resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def capture_snapshot(roots: Sequence[tuple[str, Path]] | None = None) -> dict[str, object]:
    """Capture a streaming SHA-256 baseline snapshot across all specified root directories."""
    root_specs = list(roots) if roots is not None else default_roots()
    roots_meta: dict[str, dict[str, object]] = {}
    records: list[dict[str, object]] = []

    for label, raw_dir in root_specs:
        root_dir = Path(os.path.abspath(str(raw_dir)))
        if not root_dir.is_dir():
            roots_meta[label] = {
                "exists": False,
                "path": str(root_dir),
                "files": 0,
                "bytes": 0,
            }
            continue

        file_count = 0
        byte_total = 0
        root_records: list[dict[str, object]] = []
        for dirpath, dirnames, filenames in os.walk(root_dir, followlinks=False):
            dirnames.sort()
            filenames.sort()
            base_dir = Path(dirpath)
            for fname in filenames:
                fpath = base_dir / fname
                try:
                    if fpath.is_symlink() or not fpath.is_file():
                        continue
                    st = fpath.stat()
                    sha = stream_sha256(fpath)
                except OSError as exc:
                    raise UserDataGuardError(
                        f"读取基线文件失败 ({label}/{fpath.relative_to(root_dir).as_posix()}): {type(exc).__name__}"
                    ) from exc
                rel_posix = fpath.relative_to(root_dir).as_posix()
                root_records.append(
                    {
                        "root": label,
                        "root_dir": str(root_dir),
                        "rel_path": rel_posix,
                        "size": int(st.st_size),
                        "mtime_ns": int(st.st_mtime_ns),
                        "sha256": sha,
                    }
                )
                file_count += 1
                byte_total += int(st.st_size)

        root_records.sort(key=lambda item: str(item["rel_path"]))
        records.extend(root_records)
        roots_meta[label] = {
            "exists": True,
            "path": str(root_dir),
            "files": file_count,
            "bytes": byte_total,
        }

    return {
        "schema": SCHEMA_VERSION,
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "roots": roots_meta,
        "total_files": len(records),
        "files": records,
    }


def _safe_join_rel(root_base: Path, rel_path: str) -> Path:
    parts = [p for p in str(rel_path).replace("\\", "/").split("/") if p]
    if not parts or any(p in (".", "..") for p in parts) or str(rel_path).startswith(("/", "\\")):
        raise UserDataGuardError(f"基线包含非法相对路径: {rel_path!r}")
    candidate = root_base.joinpath(*parts)
    root_abs = Path(os.path.abspath(str(root_base)))
    cand_abs = Path(os.path.abspath(str(candidate)))
    try:
        cand_abs.relative_to(root_abs)
    except ValueError as exc:
        raise UserDataGuardError(f"基线路径越界: {rel_path!r}") from exc
    return cand_abs


def verify_snapshot(
    baseline: dict[str, object],
    *,
    baseline_path: Path | None = None,
) -> dict[str, object]:
    """Verify every file recorded in ``baseline`` for zero deletions, truncations, or SHA-256 drift."""
    raw_files = baseline.get("files")
    if not isinstance(raw_files, list):
        raise UserDataGuardError("基线 JSON 缺少有效的 files 列表")
    raw_roots = baseline.get("roots")
    roots_map = raw_roots if isinstance(raw_roots, dict) else {}

    checked_files = 0
    deleted: list[dict[str, object]] = []
    modified: list[dict[str, object]] = []
    errors: list[dict[str, object]] = []

    for idx, entry in enumerate(raw_files):
        if not isinstance(entry, dict):
            errors.append({"index": idx, "error": "invalid_file_entry"})
            continue

        root_label = str(entry.get("root") or "")
        rel_path = str(entry.get("rel_path") or "")
        root_dir_str = str(entry.get("root_dir") or "")
        if not root_dir_str and root_label in roots_map and isinstance(roots_map[root_label], dict):
            root_dir_str = str(roots_map[root_label].get("path") or "")

        try:
            expected_size = int(entry["size"])
            expected_sha = str(entry["sha256"]).strip().lower()
        except (KeyError, TypeError, ValueError):
            errors.append({"root": root_label, "rel_path": rel_path, "error": "malformed_baseline_entry"})
            continue

        if not root_dir_str or len(expected_sha) != 64:
            errors.append({"root": root_label, "rel_path": rel_path, "error": "missing_root_or_sha256"})
            continue

        root_base = Path(root_dir_str)
        try:
            target = _safe_join_rel(root_base, rel_path)
        except UserDataGuardError as exc:
            errors.append({"root": root_label, "rel_path": rel_path, "error": str(exc)})
            continue

        checked_files += 1

        if not root_base.exists():
            deleted.append(
                {
                    "root": root_label,
                    "rel_path": rel_path,
                    "expected_size": expected_size,
                    "expected_sha256": expected_sha,
                    "reason": "missing_root",
                }
            )
            continue

        if not target.exists() or not target.is_file():
            deleted.append(
                {
                    "root": root_label,
                    "rel_path": rel_path,
                    "expected_size": expected_size,
                    "expected_sha256": expected_sha,
                    "reason": "deleted",
                }
            )
            continue

        try:
            st = target.stat()
            actual_size = int(st.st_size)
            actual_sha = stream_sha256(target)
        except OSError as exc:
            errors.append(
                {
                    "root": root_label,
                    "rel_path": rel_path,
                    "error": f"{type(exc).__name__}: {exc.strerror or 'io_error'}",
                }
            )
            continue

        reasons: list[str] = []
        if actual_size < expected_size:
            reasons.append("truncated")
        elif actual_size != expected_size:
            reasons.append("size_changed")
        if actual_sha != expected_sha:
            reasons.append("sha256_mismatch")

        if reasons:
            modified.append(
                {
                    "root": root_label,
                    "rel_path": rel_path,
                    "expected_size": expected_size,
                    "actual_size": actual_size,
                    "expected_sha256": expected_sha,
                    "actual_sha256": actual_sha,
                    "reasons": reasons,
                }
            )

    untouched = len(deleted) == 0 and len(modified) == 0 and len(errors) == 0
    return {
        "schema": SCHEMA_VERSION,
        "verified_at": datetime.now(timezone.utc).isoformat(),
        "baseline": str(baseline_path) if baseline_path is not None else "",
        "untouched": untouched,
        "checked_files": checked_files,
        "deleted": deleted,
        "modified": modified,
        "errors": errors,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Zero-touch user-data snapshot and SHA-256 integrity verifier"
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_snap = sub.add_parser("snapshot", help="Capture streaming SHA-256 baseline JSON for user-data roots")
    p_snap.add_argument("--out", required=True, type=Path, help="Output baseline JSON path")
    p_snap.add_argument(
        "--roots",
        action="append",
        nargs="+",
        default=None,
        metavar="LABEL=PATH",
        help="Explicit root directories as label=path pairs (defaults to COZONE & OmniGrab AppData roots)",
    )

    p_ver = sub.add_parser("verify", help="Verify user-data roots against an existing baseline JSON")
    p_ver.add_argument("--baseline", required=True, type=Path, help="Input baseline JSON path")
    p_ver.add_argument("--report", type=Path, default=None, help="Output audit JSON path")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        if args.cmd == "snapshot":
            flat_roots: list[str] | None = None
            if args.roots:
                flat_roots = [item for group in args.roots for item in group]
            roots = parse_roots_arg(flat_roots)
            snapshot = capture_snapshot(roots)
            _write_json_atomic(args.out, snapshot)
            summary = {
                "schema": snapshot["schema"],
                "captured_at": snapshot["captured_at"],
                "out": str(args.out.resolve()),
                "total_files": snapshot["total_files"],
                "roots": snapshot["roots"],
            }
            print(json.dumps(summary, ensure_ascii=False))
            return 0

        if args.cmd == "verify":
            bpath = args.baseline.resolve()
            if not bpath.is_file():
                raise UserDataGuardError(f"基线文件不存在: {bpath}")
            try:
                baseline = json.loads(bpath.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise UserDataGuardError(f"无法读取或解析基线 JSON ({bpath}): {exc}") from exc
            if not isinstance(baseline, dict):
                raise UserDataGuardError(f"基线 JSON 顶层必须为对象: {bpath}")
            audit = verify_snapshot(baseline, baseline_path=bpath)
            if args.report is not None:
                _write_json_atomic(args.report, audit)
            summary = {
                "untouched": audit["untouched"],
                "checked_files": audit["checked_files"],
                "deleted_count": len(audit["deleted"]),  # type: ignore[arg-type]
                "modified_count": len(audit["modified"]),  # type: ignore[arg-type]
                "error_count": len(audit["errors"]),  # type: ignore[arg-type]
                "report": str(args.report.resolve()) if args.report is not None else "",
            }
            print(json.dumps(summary, ensure_ascii=False))
            return 0 if audit["untouched"] else 1

        raise UserDataGuardError(f"未知子命令: {args.cmd}")
    except UserDataGuardError as exc:
        print(f"USER_DATA_GUARD_ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
