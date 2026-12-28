"""Unified release manifest, documentation link/version hygiene, and local delivery gate (D01 + D02).

Used by:
- ``build.ps1`` (``prepare-docs`` before packaging, ``manifest`` after building the installer)
- ``deliver.ps1`` & ``build_latest.ps1`` (``verify-manifest`` preflight and ``verify-delivery`` postflight)
- ``tests/test_v104_release.py`` (positive and negative release/delivery validation)
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import marshal
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import zipfile
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import cozone  # noqa: E402
from cozone.core import app_updater  # noqa: E402

COMPANION_NAME = "OmniGrab-native-sources-v0.26.0.zip"
COMPANION_SHA256 = "f2a433590bb6581308c137d31cda2cac599bde8dd5c530701da2ff9c07c64f8b"
WIN_MANIFEST_NAME = "SHA256SUMS-win64.txt"
MACOS_MANIFEST_NAME = "SHA256SUMS-macos.txt"
PACK_MANIFEST_NAME = "SHA256SUMS.txt"
DELIVERY_RECEIPT_NAME = "交付回执.json"
V140_MAX_SETUP_MB = 495.0
V150_MAX_SETUP_MB = 495.0

_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")
_INIT_VERSION_RE = re.compile(r'__version__\s*=\s*["\']([^"\']+)["\']')
_WIN_ZIP_NAME_RE = re.compile(r"^cozone-win64(?:-lite)?-v(\d+\.\d+\.\d+)\.zip$", re.IGNORECASE)
_WIN_ANY_ZIP_RE = re.compile(r"^cozone-win64.*\.zip$", re.IGNORECASE)
_WIN_INLINE_ZIP_MENTION_RE = re.compile(r"\bCOZONE-win64(?:-[A-Za-z0-9._-]+)?\.zip\b", re.IGNORECASE)
_MD_LINK_RE = re.compile(r"(!?\[([^\]]*)\])\(([^)]+)\)")
_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")

REQUIRED_THEMES = ("obsidian", "alabaster")
REQUIRED_WORKSPACE_NAMES = ("影院", "直播", "音乐", "采集", "电子书")

FORBIDDEN_DISCLOSURE_RE = re.compile(r"javdb|五击|五次|连点|隐藏入口|隐藏工作区", re.IGNORECASE)
_ALWAYS_FORBIDDEN_README_RE = re.compile(r"五击|五次|隐藏入口|隐藏工作区", re.IGNORECASE)

FORBIDDEN_STATE_EXACT_NAMES = frozenset(
    {
        "password_vault.json",
        "browser_bridge.json",
        "db_p5_state.json",
        "db_cache_state.json",
        "search_history.json",
        "tasks.json",
        "tasks_readonly_delta.json",
        "music_last_session.json",
        "library_playback.json",
    }
)
FORBIDDEN_STATE_SUFFIXES = (
    ".db",
    ".db-wal",
    ".db-shm",
    ".db-journal",
    ".sqlite",
    ".sqlite3",
    ".sqlite3-wal",
    ".sqlite3-shm",
    ".bin",
)
# Legitimate Chromium V8 snapshot & static bundled resource binaries shipped inside full bundles.
_ALLOWED_BUNDLE_BIN_PATHS = frozenset(
    {
        "cozone/_internal/pyside6/resources/v8_context_snapshot.bin",
        "cozone/_internal/pyside6/resources/v8_context_snapshot.debug.bin",
        "cozone/_internal/pyside6/resources/snapshot_blob.bin",
        "cozone/_internal/cozone/resources/p5_cover_mask.bin",
    }
)
_FFMPEG_EXE_RE = re.compile(r"^ffmpeg(?:[-._].+)?\.exe$", re.IGNORECASE)
_BARE_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_REAL_FULL_ZIP_MIN_BYTES = 10 * 1024 * 1024
_PYZ_MAGIC = b"PYZ\x00"
_MACOS_ACTIVE_ASSET_RE = re.compile(
    r"\b(?:COZONE-macos-[A-Za-z0-9._-]+\.dmg|SHA256SUMS-macos(?:-[A-Za-z0-9._-]+)?\.txt)\b",
    re.IGNORECASE,
)
_MACOS_WORKFLOW_TEXT_RE = re.compile(
    r"build_macos\.sh|COZONE-macos-|SHA256SUMS-macos",
    re.IGNORECASE,
)


class ReleaseGateError(RuntimeError):
    """Raised when any D01/D02 release or delivery gate check fails."""


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest().lower()


def validate_version_str(version: str) -> str:
    ver = str(version or "").strip().lstrip("vV")
    if not _VERSION_RE.fullmatch(ver):
        raise ReleaseGateError(f"非法版本号格式（需为 major.minor.patch）: {version!r}")
    return ver


def _version_tuple(version: str) -> tuple[int, int, int]:
    major, minor, patch = validate_version_str(version).split(".")
    return (int(major), int(minor), int(patch))


def _read_repo_package_version(repo_root: Path) -> str | None:
    """Read ``__version__`` from ``<repo_root>/cozone/__init__.py`` when present on disk."""
    init_py = repo_root.resolve() / "cozone" / "__init__.py"
    if not init_py.is_file():
        return None
    try:
        raw = init_py.read_text(encoding="utf-8-sig")
    except OSError:
        return None
    m = _INIT_VERSION_RE.search(raw)
    return m.group(1).strip() if m else None


def check_forbidden_disclosure(text: str, label: str) -> None:
    """Reject any user-facing doc or guide containing ``FORBIDDEN_DISCLOSURE_RE`` terms."""
    matches = FORBIDDEN_DISCLOSURE_RE.findall(text)
    if matches:
        uniq = sorted({m.lower() for m in matches})
        raise ReleaseGateError(f"{label} 含禁止披露词 ({len(matches)} 处): {', '.join(uniq)}")


def check_readme_forbidden_disclosure(readme_text: str, version: str, *, label: str = "README.md") -> None:
    """Check README against forbidden disclosure terms while preserving pre-1.0.5 historical records."""
    always_hits = _ALWAYS_FORBIDDEN_README_RE.findall(readme_text)
    if always_hits:
        uniq = sorted({m.lower() for m in always_hits})
        raise ReleaseGateError(f"{label} 含禁止披露词 ({len(always_hits)} 处): {', '.join(uniq)}")

    ver = validate_version_str(version)
    if _version_tuple(ver) < (1, 0, 5):
        return

    current_part, sep, history_part = readme_text.partition("## 历史版本记录")
    check_forbidden_disclosure(current_part, f"{label}（当前版本说明）")
    if sep:
        marker = f"### v{ver}"
        pos = history_part.find(marker)
        if pos >= 0:
            after = history_part[pos + len(marker) :]
            next_hdr = re.search(r"\r?\n###\s+v\d+", after)
            ver_section = history_part[pos : pos + len(marker) + (next_hdr.start() if next_hdr else len(after))]
            check_forbidden_disclosure(ver_section, f"{label}（v{ver} 变更记录）")


def find_forbidden_state_files(rel_paths: Iterable[str], *, allow_qt_v8_bin: bool = False) -> list[str]:
    """Return paths matching forbidden user-state databases, cookies, secrets, or DPAPI blobs."""
    violations: list[str] = []
    for raw in rel_paths:
        norm = str(raw).replace("\\", "/").lstrip("/")
        if not norm or norm.endswith("/"):
            continue
        low = norm.lower()
        base = os.path.basename(low)
        if not base:
            continue
        if allow_qt_v8_bin and low in _ALLOWED_BUNDLE_BIN_PATHS:
            continue
        is_forbidden = (
            base in FORBIDDEN_STATE_EXACT_NAMES
            or any(base.startswith(f"{name}.") for name in FORBIDDEN_STATE_EXACT_NAMES)
            or base.startswith("cookies")
            or any(base.endswith(suf) for suf in FORBIDDEN_STATE_SUFFIXES)
        )
        if is_forbidden:
            violations.append(norm)
    return sorted(set(violations))


def verify_no_forbidden_state_files(
    rel_paths: Iterable[str],
    context: str,
    *,
    allow_qt_v8_bin: bool = False,
) -> None:
    bad = find_forbidden_state_files(rel_paths, allow_qt_v8_bin=allow_qt_v8_bin)
    if bad:
        sample = ", ".join(bad[:10])
        raise ReleaseGateError(f"{context} 含有禁止打包的用户状态或机密文件 ({len(bad)} 项): {sample}")


def verify_runtime_executables(
    names: Iterable[str],
    *,
    require_webengine: bool = True,
) -> dict[str, str]:
    """Verify bundled runtime executables exist in a full/strict release archive."""
    all_names = sorted(str(n).replace("\\", "/") for n in names)
    found: dict[str, str] = {}
    for arc in all_names:
        low = arc.lower()
        base = os.path.basename(low)
        if "COZONE.exe" not in found and low == "cozone/cozone.exe":
            found["COZONE.exe"] = arc
        elif "ffmpeg.exe" not in found and _FFMPEG_EXE_RE.fullmatch(base):
            found["ffmpeg.exe"] = arc
        elif "deno.exe" not in found and base == "deno.exe":
            found["deno.exe"] = arc
        elif "QtWebEngineProcess.exe" not in found and base == "qtwebengineprocess.exe":
            found["QtWebEngineProcess.exe"] = arc

    required = ["COZONE.exe", "ffmpeg.exe", "deno.exe"]
    if require_webengine:
        required.append("QtWebEngineProcess.exe")
    missing = [exe for exe in required if exe not in found]
    if missing:
        raise ReleaseGateError(f"发行包缺少必选运行时可执行文件: {', '.join(missing)}")
    return found


def _is_real_full_release_zip(zip_path: Path, names: set[str], zf: zipfile.ZipFile) -> bool:
    """Detect whether ``zip_path`` is a real full release archive rather than a tiny simulated stub."""
    if "-lite-" in zip_path.name.lower():
        return False
    lower_map = {n.lower(): n for n in names}
    marker_key = "cozone/_internal/cozone_variant.txt"
    if marker_key in lower_map:
        variant_val = zf.read(lower_map[marker_key]).decode("utf-8", errors="replace").strip().lower()
        if variant_val == "lite":
            return False
        if variant_val == "full":
            return True
    try:
        if zip_path.stat().st_size >= _REAL_FULL_ZIP_MIN_BYTES:
            return True
    except OSError:
        pass
    if any(n.startswith("cozone/_internal/pyside6/") for n in lower_map):
        return True
    if any(n.endswith("/deno.exe") or n.endswith("/qtwebengineprocess.exe") for n in lower_map):
        return True
    return False


def _is_zip_doc_member(arc_name: str) -> bool:
    norm = arc_name.replace("\\", "/")
    low = norm.lower()
    if not low.startswith("cozone/") or low.startswith("cozone/_internal/"):
        return False
    return low.endswith(".md") or low.endswith(".txt")


def _write_json_report(path: Path, payload: dict[str, object]) -> None:
    target = path.resolve()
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


def expected_zip_name(version: str, variant: str) -> str:
    ver = validate_version_str(version)
    v = str(variant or "").strip().lower()
    if v == "full":
        return f"COZONE-win64-v{ver}.zip"
    if v == "lite":
        return f"COZONE-win64-lite-v{ver}.zip"
    raise ReleaseGateError(f"未知包型 variant: {variant!r}")


def expected_windows_name(version: str, variant: str = "full") -> str:
    """Read old release records for audits, but require installers from v1.0.9 onward."""
    ver = validate_version_str(version)
    v = str(variant or "").strip().lower()
    if _version_tuple(ver) < (1, 0, 9):
        return expected_zip_name(ver, v)
    if v != "full":
        raise ReleaseGateError("Windows 向导安装程序仅发布完整版")
    return f"COZONE-Setup-win64-v{ver}.exe"


def expected_macos_name(version: str, arch: str = "arm64", variant: str = "full") -> str:
    """Return the canonical macOS ``.dmg`` asset filename for ``version``, ``arch``, and ``variant``."""
    ver = validate_version_str(version)
    norm_arch = app_updater.normalize_macos_arch(arch)
    if norm_arch not in ("arm64", "x86_64"):
        raise ReleaseGateError(f"未知 macOS 架构: {arch!r}")
    v = str(variant or "").strip().lower()
    if v == "full":
        return f"COZONE-macos-{norm_arch}-v{ver}.dmg"
    if v == "lite":
        return f"COZONE-macos-{norm_arch}-lite-v{ver}.dmg"
    raise ReleaseGateError(f"未知包型 variant: {variant!r}")


def _make_minimal_pe_bytes(extra: bytes = b"") -> bytes:
    """Construct a minimal syntactically valid AMD64 PE32+ binary (accepted by both PE checks and Windows Shell)."""
    dos = bytearray(0x40)
    dos[0:2] = b"MZ"
    struct.pack_into("<I", dos, 0x3C, 0x40)
    coff = struct.pack("<HHIIIHH", 0x8664, 0, 0, 0, 0, 240, 0x0022)
    opt = bytearray(240)
    struct.pack_into("<H", opt, 0, 0x020B)
    return bytes(dos) + b"PE\x00\x00" + coff + bytes(opt) + extra


def verify_pe_installer(path: Path) -> None:
    """Validate that ``path`` exists and carries a structurally valid Windows PE header (``MZ`` + ``PE\\0\\0``)."""
    if not path.is_file():
        raise ReleaseGateError(f"缺少安装程序: {path}")
    size = path.stat().st_size
    if size < 68:
        raise ReleaseGateError(f"安装程序体积异常或没有有效的 Windows PE 头: {path.name}")
    with path.open("rb") as stream:
        header = stream.read(64)
        if len(header) < 64 or header[:2] != b"MZ":
            raise ReleaseGateError(f"安装程序没有有效的 Windows PE 头: {path.name}")
        offset = int.from_bytes(header[60:64], "little")
        if offset < 64 or offset + 4 > size:
            raise ReleaseGateError(f"安装程序没有有效的 Windows PE 头: {path.name}")
        stream.seek(offset)
        if stream.read(4) != b"PE\x00\x00":
            raise ReleaseGateError(f"安装程序没有有效的 Windows PE 头: {path.name}")


_check_installer = verify_pe_installer


def verify_setup_size_limit(path: Path, max_setup_mb: float | None) -> dict[str, object] | None:
    """Enforce an optional maximum size ceiling (in MiB, 1 MiB = 1024*1024 bytes) on a Windows Setup EXE."""
    if max_setup_mb is None:
        return None
    limit_mb = float(max_setup_mb)
    if limit_mb <= 0:
        raise ReleaseGateError(f"--max-setup-mb 必须为正数，收到: {max_setup_mb!r}")
    if not path.is_file():
        raise ReleaseGateError(f"缺少安装程序，无法校验体积上限: {path}")
    size_bytes = path.stat().st_size
    size_mb = size_bytes / (1024.0 * 1024.0)
    limit_bytes = int(round(limit_mb * 1024.0 * 1024.0))
    if size_bytes > limit_bytes:
        raise ReleaseGateError(
            f"安装程序体积超限 ({path.name}): 实际 {size_mb:.2f} MB ({size_bytes} bytes) "
            f"> 上限 {limit_mb:.2f} MB ({limit_bytes} bytes)"
        )
    return {
        "file": path.name,
        "size_bytes": size_bytes,
        "size_mb": round(size_mb, 2),
        "max_setup_mb": round(limit_mb, 2),
        "within_limit": True,
    }


def verify_no_windows_zip_packages(
    directory: Path,
    *,
    allow_historical_before: tuple[int, int, int] | None = None,
    context: str = "",
) -> None:
    """Reject Windows ``.zip`` packages in release or desktop delivery directories.

    - When ``allow_historical_before`` is ``None`` (desktop delivery dir for v1.0.9+),
      ANY ``*.zip`` file anywhere under ``directory`` is rejected.
    - When ``allow_historical_before`` is a version tuple (e.g. ``(1, 0, 9)`` for ``release/``),
      pre-threshold historical ``COZONE-win64-v<old>.zip`` archives are preserved untouched while
      any ``>= threshold`` or unversioned ``COZONE-win64*.zip`` is rejected.
    """
    base = directory.resolve()
    if not base.is_dir():
        return
    ctx = context or str(base)
    bad: list[str] = []
    if allow_historical_before is None:
        for item in sorted(base.rglob("*")):
            if item.is_file() and item.name.lower().endswith(".zip"):
                bad.append(item.relative_to(base).as_posix())
        if bad:
            raise ReleaseGateError(f"{ctx} 不得混入任何 ZIP 压缩包: {', '.join(bad[:10])}")
        return

    for item in sorted(base.rglob("*")):
        if not item.is_file() or not item.name.lower().endswith(".zip"):
            continue
        rel = item.relative_to(base).as_posix()
        if item.parent == base:
            m = _WIN_ZIP_NAME_RE.fullmatch(item.name)
            if m and _version_tuple(m.group(1)) < allow_historical_before:
                continue
        bad.append(rel)
    if bad:
        raise ReleaseGateError(f"{ctx} 严禁存在或混入 Windows ZIP 发行包: {', '.join(bad[:10])}")


def _installer_payload(folder: Path, version: str) -> dict[str, str]:
    """Check the Inno source tree and record hashes for an installed-file comparison."""
    if not folder.is_dir():
        raise ReleaseGateError(f"安装器输入目录不存在: {folder}")
    files = sorted(f for f in folder.rglob("*") if f.is_file())
    paths = [f.relative_to(folder).as_posix() for f in files]
    stray_win_zips = [p for p in paths if _WIN_ANY_ZIP_RE.fullmatch(os.path.basename(p))]
    if stray_win_zips:
        raise ReleaseGateError(f"安装器输入目录不得包含 Windows ZIP 发行包: {', '.join(stray_win_zips[:5])}")
    members = ["COZONE/" + rel for rel in paths]
    verify_no_forbidden_state_files(members, str(folder), allow_qt_v8_bin=True)
    verify_runtime_executables(members)
    verify_bundle_docs(folder, version)
    return {rel: sha256_file(f) for rel, f in zip(paths, files)}


def external_test_doc_candidates(version: str) -> list[str]:
    """Return candidate filenames in ``docs/`` for ``version`` (most specific first)."""
    ver = validate_version_str(version)
    major, minor, patch = ver.split(".")
    if int(major) >= 1:
        cands = [
            f"v{major}{minor}{patch}-external-test.md",
            f"v{major}.{minor}.{patch}-external-test.md",
            f"v{major}{minor.zfill(2)}{patch.zfill(2)}-external-test.md",
        ]
    else:
        cands = [
            f"v{major}.{minor}.{patch}-external-test.md",
            f"v{major}{minor.zfill(2)}{patch}-external-test.md",
            f"v{major}{minor.zfill(2)}{patch.zfill(2)}-external-test.md",
        ]
    if int(major) == 0 and int(patch) == 0:
        cands.append(f"v{major}{minor.zfill(2)}-external-test.md")
    out: list[str] = []
    for c in cands:
        if c not in out:
            out.append(c)
    return out


def resolve_external_test_doc(repo_root: Path, version: str) -> Path:
    ver = validate_version_str(version)
    docs_dir = repo_root / "docs"
    exact_v_re = re.compile(rf"(?<!\d)(?<!\d\.)v{re.escape(ver)}(?!(?:\.\d|\d))")
    exact_num_re = re.compile(rf"(?<!\d)(?<!\d\.){re.escape(ver)}(?!(?:\.\d|\d))")
    for name in external_test_doc_candidates(ver):
        cand = docs_dir / name
        if cand.is_file():
            txt = cand.read_text(encoding="utf-8")
            if not exact_v_re.search(txt) or not exact_num_re.search(txt):
                raise ReleaseGateError(
                    f"外测说明文档版本不匹配: {cand} 未包含完整版本号 {ver}"
                )
            return cand
    raise ReleaseGateError(
        f"未找到与版本 v{ver} 精确匹配的外测说明文档（候选: {external_test_doc_candidates(ver)}）"
    )


def _split_md_target(raw_target: str) -> str:
    target = raw_target.strip()
    if target.startswith("<") and ">" in target:
        target = target[1 : target.index(">")].strip()
    else:
        target = target.split()[0] if target.split() else ""
    if "#" in target:
        target = target.split("#", 1)[0]
    if "?" in target:
        target = target.split("?", 1)[0]
    return target.strip()


def find_broken_markdown_links(root_dir: Path, md_files: Iterable[Path] | None = None) -> list[tuple[str, str]]:
    """Scan markdown files under ``root_dir`` and return ``(rel_md_path, raw_target)`` for any missing local target."""
    base = root_dir.resolve()
    files = list(md_files) if md_files is not None else sorted(base.rglob("*.md"))
    broken: list[tuple[str, str]] = []
    for md in files:
        md_resolved = md.resolve()
        text = md_resolved.read_text(encoding="utf-8")
        in_fence = False
        for line in text.splitlines():
            stripped = line.lstrip()
            if stripped.startswith("```") or stripped.startswith("~~~"):
                in_fence = not in_fence
                continue
            if in_fence:
                continue
            for m in _MD_LINK_RE.finditer(line):
                prefix = m.group(1)
                raw_target = m.group(3)
                if prefix.startswith("!"):
                    # Image links are checked too if relative
                    pass
                clean = _split_md_target(raw_target)
                if not clean or _SCHEME_RE.match(clean) or clean.startswith("//"):
                    continue
                resolved = (md_resolved.parent / clean).resolve()
                try:
                    resolved.relative_to(base)
                    in_root = True
                except ValueError:
                    in_root = False
                if not in_root or not resolved.exists():
                    rel_md = md_resolved.relative_to(base).as_posix()
                    broken.append((rel_md, clean))
    return broken


def _rewrite_unbundled_markdown_links(md_path: Path, bundle_root: Path) -> None:
    """Convert links pointing to repo-only development archives into explicit inline archive citations."""
    base = bundle_root.resolve()
    md_resolved = md_path.resolve()
    text = md_resolved.read_text(encoding="utf-8")
    out_lines: list[str] = []
    in_fence = False
    changed = False

    def _replace(match: re.Match[str]) -> str:
        nonlocal changed
        full_Bracket = match.group(1)
        label = match.group(2)
        raw_target = match.group(3)
        clean = _split_md_target(raw_target)
        if not clean or _SCHEME_RE.match(clean) or clean.startswith("//"):
            return match.group(0)
        resolved = (md_resolved.parent / clean).resolve()
        try:
            resolved.relative_to(base)
            in_bundle = True
        except ValueError:
            in_bundle = False
        if in_bundle and resolved.exists():
            return match.group(0)
        changed = True
        if full_Bracket.startswith("!"):
            return f"{label}（`{clean}`）" if label else f"`{clean}`"
        if label and label != clean:
            return f"{label}（源码仓库归档：`{clean}`）"
        return f"`{clean}`"

    for line in text.splitlines(keepends=True):
        stripped = line.lstrip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_fence = not in_fence
            out_lines.append(line)
            continue
        if in_fence:
            out_lines.append(line)
            continue
        out_lines.append(_MD_LINK_RE.sub(_replace, line))

    if changed:
        md_resolved.write_text("".join(out_lines), encoding="utf-8", newline="")


def verify_readme_content(readme_text: str, version: str, *, check_history_preserved: bool = True) -> None:
    ver = validate_version_str(version)
    current_part, sep, history_part = readme_text.partition("## 历史版本记录")
    if not sep:
        raise ReleaseGateError("README.md 缺少「## 历史版本记录」分节")

    first_line = current_part.lstrip("\ufeff").splitlines()[0] if current_part.strip() else ""
    if f"v{ver}" not in first_line:
        raise ReleaseGateError(f"README.md 标题未更新为当前版本 v{ver}: {first_line!r}")
    if f"当前版本：**v{ver}**" not in current_part:
        raise ReleaseGateError(f"README.md 缺少当前版本声明 **v{ver}**")
    if expected_windows_name(ver) not in current_part:
        raise ReleaseGateError(f"README.md 发行包表缺少 {expected_windows_name(ver)}")
    if _version_tuple(ver) >= (1, 0, 9):
        for retired_zip in (f"COZONE-win64-v{ver}.zip", f"COZONE-win64-lite-v{ver}.zip"):
            if retired_zip in current_part:
                raise ReleaseGateError(f"README.md 当前版本说明仍残留已退役的 Windows ZIP 包名: {retired_zip}")
        inline_zips = sorted({m.group(0) for m in _WIN_INLINE_ZIP_MENTION_RE.finditer(current_part)})
        if inline_zips:
            raise ReleaseGateError(
                f"README.md 当前版本说明仍残留已退役的 Windows ZIP 包名: {', '.join(inline_zips)}"
            )
    if "五大主工作台" not in current_part:
        raise ReleaseGateError("README.md 当前架构未声明「五大主工作台」")
    if "四大主工作台" in current_part:
        raise ReleaseGateError("README.md 当前架构仍残留旧文案「四大主工作台」")
    for ws in REQUIRED_WORKSPACE_NAMES:
        if f"**{ws}**" not in current_part:
            raise ReleaseGateError(f"README.md 五大工作台缺少：{ws}")
    if "Ctrl+Shift+5" not in current_part or "Ctrl+Shift+1 / 2 / 3 / 4 / 5" not in current_part:
        raise ReleaseGateError("README.md 缺少电子书第五工作台快捷键 Ctrl+Shift+5 / Ctrl+Shift+1..5 说明")
    if "Start-COZONE-Test.cmd" not in current_part or "--test-profile" not in current_part:
        raise ReleaseGateError("README.md 缺少隔离启动步骤（Start-COZONE-Test.cmd / --test-profile）")
    for theme in REQUIRED_THEMES:
        if theme not in current_part:
            raise ReleaseGateError(f"README.md 缺少四主题说明：{theme}")

    if check_history_preserved:
        for hist_ver in ("### v1.0.0", "### v0.99.0", "### v0.98.0"):
            if hist_ver not in history_part:
                raise ReleaseGateError(f"README.md 历史版本记录被破坏，缺少原版本号段落：{hist_ver}")


def verify_external_test_doc_content(text: str, version: str) -> None:
    ver = validate_version_str(version)
    first_line = text.lstrip("\ufeff").splitlines()[0] if text.strip() else ""
    if f"v{ver}" not in first_line:
        raise ReleaseGateError(f"外测说明标题版本不匹配（期望 v{ver}）: {first_line!r}")
    if expected_windows_name(ver) not in text:
        raise ReleaseGateError(f"外测说明未包含完整包名 {expected_windows_name(ver)}")
    if _version_tuple(ver) >= (1, 0, 9):
        for retired_zip in (f"COZONE-win64-v{ver}.zip", f"COZONE-win64-lite-v{ver}.zip"):
            if retired_zip in text:
                raise ReleaseGateError(f"外测说明仍残留已退役的 Windows ZIP 包名: {retired_zip}")
        inline_zips = sorted({m.group(0) for m in _WIN_INLINE_ZIP_MENTION_RE.finditer(text)})
        if inline_zips:
            raise ReleaseGateError(f"外测说明仍残留已退役的 Windows ZIP 包名: {', '.join(inline_zips)}")
    if f'"{ver}"' not in text and f"`{ver}`" not in text:
        raise ReleaseGateError(f"外测说明未包含精确版本核对项 {ver}")
    for old_leak in ("确认当前版本显示为 `1.0.0`", 'version` 为 `"1.0.0"`', "版本号（`1.0.0`）"):
        if old_leak in text and ver != "1.0.0":
            raise ReleaseGateError(f"外测说明仍残留旧版 1.0.0 检查要求: {old_leak}")
    if _version_tuple(ver) >= (1, 1, 0):
        for prev_leak in (
            "确认显示的版本号为 `1.0.9`",
            '结果中版本为 `"1.0.9"`',
            "版本号（`1.0.9`）",
            "COZONE-Setup-win64-v1.0.9.exe",
        ):
            if prev_leak in text:
                raise ReleaseGateError(f"外测说明仍残留旧版 1.0.9 检查要求: {prev_leak}")
    if _version_tuple(ver) >= (1, 1, 5):
        for prev_114 in (
            "确认当前显示的版本号为 `1.1.4`",
            '输出 JSON 中版本为 `"1.1.4"`',
            "版本号（`1.1.4`）",
            "COZONE-Setup-win64-v1.1.4.exe",
        ):
            if prev_114 in text:
                raise ReleaseGateError(f"外测说明仍残留旧版 1.1.4 检查要求: {prev_114}")
    if _version_tuple(ver) >= (1, 3, 0):
        for prev_126 in (
            "确认当前显示的版本号为 `1.2.6`",
            '输出 JSON 中版本为 `"1.2.6"`',
            "版本号（`1.2.6`）",
            "COZONE-Setup-win64-v1.2.6.exe",
        ):
            if prev_126 in text:
                raise ReleaseGateError(f"外测说明仍残留旧版 1.2.6 检查要求: {prev_126}")
    if _version_tuple(ver) >= (1, 4, 0):
        for prev_130 in (
            "确认当前显示的版本号为 `1.3.0`",
            '输出 JSON 中版本为 `"1.3.0"`',
            "版本号（`1.3.0`）",
            "COZONE-Setup-win64-v1.3.0.exe",
        ):
            if prev_130 in text:
                raise ReleaseGateError(f"外测说明仍残留旧版 1.3.0 检查要求: {prev_130}")
    if _version_tuple(ver) >= (1, 5, 0):
        for prev_140 in (
            "确认当前显示的版本号为 `1.4.0`",
            '输出 JSON 中版本为 `"1.4.0"`',
            "版本号（`1.4.0`）",
            "COZONE-Setup-win64-v1.4.0.exe",
        ):
            if prev_140 in text:
                raise ReleaseGateError(f"外测说明仍残留旧版 1.4.0 检查要求: {prev_140}")
    if _version_tuple(ver) >= (1, 10, 0):
        if "1.9.0" in text:
            raise ReleaseGateError("外测说明仍残留旧版 1.9.0 检查要求: 1.9.0")
        if "v190" in text.lower():
            raise ReleaseGateError("外测说明仍残留旧版 v190 标识: v190")
    for kw, desc in (
        ("电子书", "电子书第五工作台"),
        ("Ctrl+Shift+1 / 2 / 3 / 4 / 5", "五工作台快捷键"),
        ("Start-COZONE-Test.cmd", "隔离启动脚本"),
        ("--test-profile", "隔离配置参数"),
        ("tasks.json", "锁住队列只读保护"),
        ("只读保护", "队列只读保护说明"),
        ("同一目录", "同名同目录电子书导出"),
    ):
        if kw not in text:
            raise ReleaseGateError(f"外测说明缺少关键验收项（{desc}: {kw}）")
    for theme in REQUIRED_THEMES:
        if theme not in text:
            raise ReleaseGateError(f"外测说明缺少四主题检查项: {theme}")
    check_forbidden_disclosure(text, "外测说明")


def load_spec_retired_modules(
    spec_path: Path | None = None,
    *,
    include_dead: bool = True,
    include_dev: bool = False,
) -> tuple[str, ...]:
    """Load retired/excluded module prefixes from ``COZONE.spec`` via AST."""
    spec = (spec_path or (REPO_ROOT / "COZONE.spec")).resolve()
    if not spec.is_file():
        raise ReleaseGateError(f"缺少打包配置文件: {spec}")
    try:
        tree = ast.parse(spec.read_text(encoding="utf-8-sig"), filename=str(spec))
    except (OSError, SyntaxError) as exc:
        raise ReleaseGateError(f"解析 {spec.name} 失败: {exc}") from exc

    want_vars = ["RETIRED_UI_MODULES"]
    if include_dead:
        want_vars.append("DEAD_RUNTIME_MODULES")
    if include_dev:
        want_vars.append("DEV_TOOL_EXCLUDES")

    found: dict[str, tuple[str, ...]] = {}
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if isinstance(target, ast.Name) and target.id in want_vars:
                try:
                    raw_val = ast.literal_eval(node.value)
                except (ValueError, SyntaxError) as exc:
                    raise ReleaseGateError(f"{spec.name} 中 {target.id} 不是常量元组: {exc}") from exc
                if not isinstance(raw_val, (tuple, list)):
                    raise ReleaseGateError(f"{spec.name} 中 {target.id} 必须为元组或列表")
                found[target.id] = tuple(str(x).strip() for x in raw_val if str(x).strip())

    if "RETIRED_UI_MODULES" not in found:
        raise ReleaseGateError(f"{spec.name} 未定义 RETIRED_UI_MODULES")

    ordered: list[str] = []
    seen: set[str] = set()
    for var_name in want_vars:
        for mod in found.get(var_name, ()):
            if mod not in seen:
                seen.add(mod)
                ordered.append(mod)
    return tuple(ordered)


def _parse_pyz_toc_from_bytes(blob: bytes) -> set[str] | None:
    """Extract module names from a raw PYZ archive or embedded ``PYZ\\x00`` stream."""
    pos = blob.find(_PYZ_MAGIC)
    while pos >= 0:
        if pos + 12 <= len(blob):
            toc_offset = struct.unpack("!i", blob[pos + 8 : pos + 12])[0]
            toc_start = pos + toc_offset
            if 12 <= toc_offset and toc_start < len(blob):
                try:
                    toc = marshal.loads(blob[toc_start:])
                except (ValueError, EOFError, TypeError):
                    toc = None
                if isinstance(toc, dict) and all(isinstance(k, str) for k in toc):
                    return set(toc.keys())
                if isinstance(toc, (list, tuple)) and toc:
                    names: set[str] = set()
                    valid = True
                    for item in toc:
                        if isinstance(item, (list, tuple)) and len(item) >= 2 and isinstance(item[0], str):
                            names.add(item[0])
                        else:
                            valid = False
                            break
                    if valid and names:
                        return names
        pos = blob.find(_PYZ_MAGIC, pos + 4)
    return None


def _extract_pyz_via_carchive(exe_path: Path) -> set[str] | None:
    """Read embedded PYZ module TOC from a PyInstaller executable via ``CArchiveReader`` when available."""
    try:
        from PyInstaller.archive.readers import CArchiveReader
    except ImportError:
        return None
    try:
        archive = CArchiveReader(str(exe_path))
        embedded = [name for name, entry in archive.toc.items() if entry[-1] in ("z", b"z")]
        if not embedded:
            return None
        modules: set[str] = set()
        for emb_name in embedded:
            emb = archive.open_embedded_archive(emb_name)
            toc = getattr(emb, "toc", None)
            if isinstance(toc, dict):
                modules.update(str(k) for k in toc.keys())
        return modules if modules else None
    except Exception:
        return None


def extract_pyz_module_names(target: Path) -> set[str]:
    """Extract embedded PYZ module names from ``COZONE.exe``, a dist folder, a ``.pyz`` file, or a release ``.zip``."""
    resolved = Path(target).resolve()
    if resolved.is_dir():
        cand = resolved / "COZONE.exe"
        if not cand.is_file():
            cand = resolved / "COZONE" / "COZONE.exe"
        if not cand.is_file():
            raise ReleaseGateError(f"目录内未找到 COZONE.exe，无法检查 PYZ 模块清单: {resolved}")
        resolved = cand
    if not resolved.is_file():
        raise ReleaseGateError(f"PYZ 校验目标不存在: {resolved}")

    if resolved.suffix.lower() == ".zip":
        try:
            with zipfile.ZipFile(resolved, "r") as zf:
                exe_members = [
                    n for n in zf.namelist()
                    if os.path.basename(n.replace("\\", "/")).lower() == "cozone.exe"
                ]
                if not exe_members:
                    raise ReleaseGateError(f"ZIP 内未找到 COZONE.exe: {resolved}")
                exe_bytes = zf.read(exe_members[0])
        except (zipfile.BadZipFile, OSError) as exc:
            raise ReleaseGateError(f"无法读取 ZIP 中的 COZONE.exe ({exc}): {resolved}") from exc
        with tempfile.TemporaryDirectory(prefix="cozone-pyz-check-") as td:
            tmp_exe = Path(td) / "COZONE.exe"
            tmp_exe.write_bytes(exe_bytes)
            mods = _extract_pyz_via_carchive(tmp_exe)
        if mods is not None:
            return mods
        mods = _parse_pyz_toc_from_bytes(exe_bytes)
        if mods is not None:
            return mods
        raise ReleaseGateError(f"无法从 ZIP 内 COZONE.exe 解析 PYZ 模块清单: {resolved}")

    if resolved.suffix.lower() != ".pyz":
        mods = _extract_pyz_via_carchive(resolved)
        if mods is not None:
            return mods

    raw_bytes = resolved.read_bytes()
    mods = _parse_pyz_toc_from_bytes(raw_bytes)
    if mods is not None:
        return mods
    raise ReleaseGateError(f"无法从目标提取 PYZ 模块清单（非有效 PyInstaller/PYZ 归档）: {resolved}")


def verify_pyz_no_retired_modules(
    target: Path,
    *,
    spec_path: Path | None = None,
    retired_modules: Iterable[str] | None = None,
    include_dead: bool = True,
    include_dev: bool = False,
) -> dict[str, object]:
    """Verify a frozen ``COZONE.exe``, dist folder, or ``.pyz`` archive leaks zero retired/dead modules."""
    if retired_modules is not None:
        forbidden = tuple(dict.fromkeys(str(m).strip() for m in retired_modules if str(m).strip()))
    else:
        forbidden = load_spec_retired_modules(
            spec_path=spec_path,
            include_dead=include_dead,
            include_dev=include_dev,
        )
    if not forbidden:
        raise ReleaseGateError("退役模块检查列表为空")

    modules = extract_pyz_module_names(target)
    leaked = sorted(
        name
        for name in modules
        if any(name == pref or name.startswith(pref + ".") for pref in forbidden)
    )
    if leaked:
        sample = ", ".join(leaked[:12])
        raise ReleaseGateError(f"PYZ 归档泄露已退役模块 ({len(leaked)} 项): {sample}")

    return {
        "ok": True,
        "target": str(Path(target).resolve()),
        "total_pyz_modules": len(modules),
        "checked_retired_count": len(forbidden),
        "leaked_modules": [],
    }


def verify_windows_only_workflows(repo_root: Path) -> dict[str, object]:
    """Verify ``.github/workflows`` contains zero macOS build workflows, scripts, DMG assets, or runners."""
    repo = Path(repo_root).resolve()
    wf_dir = repo / ".github" / "workflows"
    violations: list[str] = []
    checked = 0

    if wf_dir.is_dir():
        if (wf_dir / "build-macos-dmg.yml").exists():
            violations.append(".github/workflows/build-macos-dmg.yml 必须保持删除（严禁构建 macOS）")

        yaml_mod = None
        try:
            from cozone._vendor import yaml as _vendor_yaml

            yaml_mod = _vendor_yaml
        except ImportError:
            yaml_mod = None

        for wf in sorted(wf_dir.glob("*.y*ml")):
            if not wf.is_file():
                continue
            checked += 1
            rel = wf.relative_to(repo).as_posix()
            text = wf.read_text(encoding="utf-8", errors="replace")
            if _MACOS_WORKFLOW_TEXT_RE.search(text):
                violations.append(f"{rel} 引用了已禁用的 macOS 构建脚本或 DMG/清单产物")
            if yaml_mod is not None:
                try:
                    doc = yaml_mod.safe_load(text) or {}
                except Exception as exc:
                    violations.append(f"{rel} YAML 解析失败: {exc}")
                    continue
                jobs = doc.get("jobs") if isinstance(doc, dict) else {}
                if isinstance(jobs, dict):
                    for job_name, job_cfg in jobs.items():
                        if not isinstance(job_cfg, dict):
                            continue
                        runs_on = str(job_cfg.get("runs-on") or "")
                        if "macos" in runs_on.lower():
                            violations.append(f"{rel}:{job_name} 使用了禁止的 macOS runner ({runs_on})")
                        strat = job_cfg.get("strategy")
                        matrix = strat.get("matrix") if isinstance(strat, dict) else None
                        if matrix is not None and "macos" in json.dumps(matrix, ensure_ascii=False).lower():
                            violations.append(f"{rel}:{job_name} strategy.matrix 含禁止的 macOS 目标")
            elif re.search(r"runs-on\s*:\s*[^\r\n#]*macos", text, re.IGNORECASE):
                violations.append(f"{rel} 使用了禁止的 macOS runner")

    if violations:
        raise ReleaseGateError(f"Windows-only 工作流门禁失败 ({len(violations)} 项): " + "; ".join(violations[:8]))
    return {
        "ok": True,
        "workflows_dir": str(wf_dir),
        "workflows_checked": checked,
        "violations": [],
    }


def verify_windows_only_doc_hygiene(
    repo_root: Path,
    version: str | None = None,
    *,
    check_readme: bool = True,
) -> dict[str, object]:
    """Verify release docs enforce Windows-only Setup EXE delivery with zero macOS DMG or retired ZIP drift."""
    repo = Path(repo_root).resolve()
    ver = validate_version_str(version or _read_repo_package_version(repo) or cozone.__version__)
    violations: list[str] = []

    ext_doc = resolve_external_test_doc(repo, ver)
    ext_txt = ext_doc.read_text(encoding="utf-8")
    verify_external_test_doc_content(ext_txt, ver)

    ext_macos_assets = sorted({m.group(0) for m in _MACOS_ACTIVE_ASSET_RE.finditer(ext_txt)})
    if ext_macos_assets:
        violations.append(f"{ext_doc.name} 含有已禁用的 macOS 发行资产: {', '.join(ext_macos_assets)}")
    if "build_macos.sh" in ext_txt:
        violations.append(f"{ext_doc.name} 引用了 build_macos.sh")
    if _version_tuple(ver) >= (1, 3, 0) and "COZONE.app" in ext_txt:
        violations.append(f"{ext_doc.name} 仍残留 macOS COZONE.app 启动说明")

    readme_checked = False
    readme_path = repo / "README.md"
    if check_readme and readme_path.is_file():
        readme_checked = True
        readme_txt = readme_path.read_text(encoding="utf-8")
        current_part = readme_txt.partition("## 历史版本记录")[0]
        check_readme_forbidden_disclosure(readme_txt, ver, label="README.md")
        readme_macos = sorted({m.group(0) for m in _MACOS_ACTIVE_ASSET_RE.finditer(current_part)})
        if readme_macos:
            violations.append(f"README.md 当前版本说明含有已禁用的 macOS 发行资产: {', '.join(readme_macos)}")
        if "build_macos.sh" in current_part or "COZONE.app" in current_part:
            violations.append("README.md 当前版本说明含有已禁用的 macOS 构建/运行指引")
        if _version_tuple(ver) >= (1, 0, 9):
            inline_zips = sorted({m.group(0) for m in _WIN_INLINE_ZIP_MENTION_RE.finditer(current_part)})
            if inline_zips:
                violations.append(f"README.md 当前版本说明残留已退役的 Windows ZIP 包名: {', '.join(inline_zips)}")

    broken = find_broken_markdown_links(repo, [ext_doc] + ([readme_path] if readme_checked else []))
    if broken:
        sample = ", ".join(f"{m} -> {t}" for m, t in broken[:6])
        violations.append(f"发布文档存在失效本地相对链接: {sample}")

    if violations:
        raise ReleaseGateError(f"Windows-only 文档卫生门禁失败 ({len(violations)} 项): " + "; ".join(violations[:8]))
    return {
        "ok": True,
        "version": ver,
        "external_test_doc": ext_doc.name,
        "readme_checked": readme_checked,
        "violations": [],
    }


def verify_windows_only_hygiene(
    repo_root: Path,
    version: str | None = None,
    *,
    check_readme: bool = True,
) -> dict[str, object]:
    """Run combined Windows-only GitHub Actions workflow & release documentation hygiene checks."""
    wf_res = verify_windows_only_workflows(repo_root)
    doc_res = verify_windows_only_doc_hygiene(repo_root, version, check_readme=check_readme)
    return {
        "ok": True,
        "version": doc_res["version"],
        "workflows": wf_res,
        "docs": doc_res,
    }


def verify_repo_docs(repo_root: Path, version: str) -> dict[str, object]:
    """Validate repo ``README.md`` + versioned external test doc without copying into a bundle."""
    ver = validate_version_str(version)
    repo = repo_root.resolve()
    repo_readme = repo / "README.md"
    if not repo_readme.is_file():
        raise ReleaseGateError(f"仓库缺少必选发布文档: {repo_readme}")

    readme_txt = repo_readme.read_text(encoding="utf-8")
    verify_readme_content(readme_txt, ver, check_history_preserved=True)
    check_readme_forbidden_disclosure(readme_txt, ver, label="README.md")

    ext_doc = resolve_external_test_doc(repo, ver)
    ext_txt = ext_doc.read_text(encoding="utf-8")
    verify_external_test_doc_content(ext_txt, ver)
    check_forbidden_disclosure(ext_txt, ext_doc.relative_to(repo).as_posix())

    broken = find_broken_markdown_links(repo, [repo_readme, ext_doc])
    if broken:
        sample = ", ".join(f"{m} -> {t}" for m, t in broken[:8])
        raise ReleaseGateError(f"仓库 README/外测说明 存在失效本地相对链接 ({len(broken)} 处): {sample}")

    return {
        "mode": "repo-only",
        "version": ver,
        "repo": str(repo),
        "readme": str(repo_readme),
        "external_test_doc": ext_doc.name,
        "broken_links": 0,
        "forbidden_disclosure_hits": 0,
    }


def prepare_bundle_docs(repo_root: Path, bundle_dir: Path, version: str) -> dict[str, object]:
    """Copy release docs into ``bundle_dir`` and ensure zero broken relative Markdown links."""
    ver = validate_version_str(version)
    repo = repo_root.resolve()
    repo_pkg_ver = _read_repo_package_version(repo)
    if repo_pkg_ver is not None and repo_pkg_ver != ver:
        raise ReleaseGateError(
            f"仓库内 cozone.__version__ ({repo_pkg_ver!r}) 与构建目标版本 ({ver!r}) 不一致"
        )
    bundle = bundle_dir.resolve()
    if not bundle.is_dir():
        raise ReleaseGateError(f"目标打包目录不存在: {bundle}")

    ext_doc = resolve_external_test_doc(repo, ver)

    for top_doc in ("README.md", "LICENSE", "THIRD_PARTY_NOTICES.md"):
        src = repo / top_doc
        if not src.is_file():
            raise ReleaseGateError(f"仓库缺少必选发布文档: {src}")
        shutil.copy2(src, bundle / top_doc)

    launcher = repo / "assets" / "portable" / "Start-COZONE-Test.cmd"
    if not launcher.is_file():
        raise ReleaseGateError(f"仓库缺少便携隔离启动器: {launcher}")
    shutil.copy2(launcher, bundle / "Start-COZONE-Test.cmd")

    shutil.copy2(ext_doc, bundle / "外测说明.md")

    docs_dst = bundle / "docs"
    docs_dst.mkdir(parents=True, exist_ok=True)
    shutil.copy2(ext_doc, docs_dst / ext_doc.name)

    macos_doc = repo / "docs" / "macos-dmg-build.md"
    if macos_doc.is_file():
        shutil.copy2(macos_doc, docs_dst / macos_doc.name)

    for cap_doc in sorted((repo / "docs").glob("bulk-capacity-*.md")):
        shutil.copy2(cap_doc, docs_dst / cap_doc.name)

    notes_src = repo / "docs" / "notes"
    if notes_src.is_dir():
        notes_dst = docs_dst / "notes"
        notes_dst.mkdir(parents=True, exist_ok=True)
        for note in sorted(notes_src.glob("*.md")):
            shutil.copy2(note, notes_dst / note.name)

    for md_file in sorted(bundle.rglob("*.md")):
        _rewrite_unbundled_markdown_links(md_file, bundle)

    verify_bundle_docs(bundle, ver, repo_root=repo)
    return {
        "version": ver,
        "external_test_doc": ext_doc.name,
        "markdown_files": len(list(bundle.rglob("*.md"))),
    }


def verify_bundle_docs(bundle_dir: Path, version: str, *, repo_root: Path | None = None) -> None:
    ver = validate_version_str(version)
    bundle = bundle_dir.resolve()
    for req in ("README.md", "LICENSE", "THIRD_PARTY_NOTICES.md", "Start-COZONE-Test.cmd", "外测说明.md"):
        if not (bundle / req).is_file():
            raise ReleaseGateError(f"打包目录缺少必选文件: {bundle / req}")

    readme_txt = (bundle / "README.md").read_text(encoding="utf-8")
    verify_readme_content(readme_txt, ver, check_history_preserved=True)
    check_readme_forbidden_disclosure(readme_txt, ver, label="README.md")

    ext_txt = (bundle / "外测说明.md").read_text(encoding="utf-8")
    verify_external_test_doc_content(ext_txt, ver)

    for doc_file in sorted(bundle.rglob("*")):
        if not doc_file.is_file():
            continue
        rel = doc_file.relative_to(bundle).as_posix()
        rel_low = rel.lower()
        if rel_low == "readme.md" or rel_low.startswith("_internal/"):
            continue
        if rel_low.endswith((".md", ".txt")):
            check_forbidden_disclosure(doc_file.read_text(encoding="utf-8", errors="replace"), rel)

    broken = find_broken_markdown_links(bundle)
    if broken:
        sample = ", ".join(f"{m} -> {t}" for m, t in broken[:8])
        raise ReleaseGateError(f"包内 Markdown 存在失效本地相对链接 ({len(broken)} 处): {sample}")

    if repo_root is not None:
        repo = repo_root.resolve()
        repo_readme = repo / "README.md"
        if repo_readme.is_file():
            repo_readme_txt = repo_readme.read_text(encoding="utf-8")
            verify_readme_content(repo_readme_txt, ver, check_history_preserved=True)
            check_readme_forbidden_disclosure(repo_readme_txt, ver, label="README.md")
            repo_broken = find_broken_markdown_links(repo, [repo_readme, resolve_external_test_doc(repo, ver)])
            if repo_broken:
                sample = ", ".join(f"{m} -> {t}" for m, t in repo_broken[:8])
                raise ReleaseGateError(f"仓库 README/外测说明 存在失效本地相对链接: {sample}")


def verify_zip_archive_and_folder_parity(
    zip_path: Path,
    version: str,
    *,
    dist_folder: Path | None = None,
    strict_payload: bool | None = None,
) -> dict[str, object]:
    """Run CRC check, state/disclosure hygiene, runtime payload check, and optional folder parity."""
    ver = validate_version_str(version)
    if not zip_path.is_file():
        raise ReleaseGateError(f"ZIP 产物不存在: {zip_path}")

    try:
        zf_ctx = zipfile.ZipFile(zip_path, "r")
    except (zipfile.BadZipFile, OSError) as exc:
        raise ReleaseGateError(f"ZIP 无法打开或头部损坏 ({exc}): {zip_path}") from exc

    runtime_executables: dict[str, str] = {}
    enforce_runtime = False

    with zf_ctx as zf:
        try:
            bad_member = zf.testzip()
        except (zipfile.BadZipFile, zlib.error, EOFError, OSError) as exc:
            raise ReleaseGateError(f"ZIP CRC 或压缩流损坏 ({exc}): {zip_path}") from exc
        if bad_member is not None:
            raise ReleaseGateError(f"ZIP CRC 校验失败（损坏条目 {bad_member!r}）: {zip_path}")
        infos = [info for info in zf.infolist() if not info.is_dir()]
        if len(infos) < 10:
            raise ReleaseGateError(f"ZIP 条目数异常偏少 ({len(infos)}): {zip_path}")
        names = {info.filename for info in infos}

        # Unconditionally reject user-state databases, cookies, secrets, and DPAPI blobs.
        verify_no_forbidden_state_files(names, f"ZIP ({zip_path.name})", allow_qt_v8_bin=True)

        required_members = {
            "COZONE/COZONE.exe",
            "COZONE/README.md",
            "COZONE/外测说明.md",
            "COZONE/Start-COZONE-Test.cmd",
            "COZONE/LICENSE",
            "COZONE/THIRD_PARTY_NOTICES.md",
        }
        missing = sorted(required_members - names)
        if missing:
            raise ReleaseGateError(f"ZIP 缺少必选条目 {missing}: {zip_path}")

        enforce_runtime = (strict_payload is True) or (
            strict_payload is None and _is_real_full_release_zip(zip_path, names, zf)
        )
        if enforce_runtime:
            runtime_executables = verify_runtime_executables(
                names,
                require_webengine=("-lite-" not in zip_path.name.lower()),
            )

        readme_txt = zf.read("COZONE/README.md").decode("utf-8")
        verify_readme_content(readme_txt, ver, check_history_preserved=True)
        check_readme_forbidden_disclosure(readme_txt, ver, label=f"{zip_path.name}:COZONE/README.md")
        ext_txt = zf.read("COZONE/外测说明.md").decode("utf-8")
        verify_external_test_doc_content(ext_txt, ver)

        # Scan all packaged docs & guides inside the ZIP against FORBIDDEN_DISCLOSURE_RE.
        for doc_member in sorted(n for n in names if _is_zip_doc_member(n)):
            if doc_member.lower() == "cozone/readme.md":
                continue
            doc_text = zf.read(doc_member).decode("utf-8", errors="replace")
            check_forbidden_disclosure(doc_text, f"{zip_path.name}:{doc_member}")

        # Verify all Markdown relative links inside the ZIP itself!
        md_members = [n for n in sorted(names) if n.lower().endswith(".md") and n.startswith("COZONE/")]
        for md_member in md_members:
            md_text = zf.read(md_member).decode("utf-8")
            md_parent = Path(md_member).parent
            in_fence = False
            for line in md_text.splitlines():
                stripped = line.lstrip()
                if stripped.startswith("```") or stripped.startswith("~~~"):
                    in_fence = not in_fence
                    continue
                if in_fence:
                    continue
                for m in _MD_LINK_RE.finditer(line):
                    clean = _split_md_target(m.group(3))
                    if not clean or _SCHEME_RE.match(clean) or clean.startswith("//"):
                        continue
                    norm = os.path.normpath((md_parent / clean).as_posix()).replace("\\", "/")
                    if not norm.startswith("COZONE/") or (
                        norm not in names and not any(x.startswith(norm.rstrip("/") + "/") for x in names)
                    ):
                        raise ReleaseGateError(
                            f"ZIP 内 Markdown 相对链接指向不存在的包内文件: {md_member} -> {clean} ({norm})"
                        )

        if dist_folder is not None:
            folder = dist_folder.resolve()
            if not folder.is_dir():
                raise ReleaseGateError(f"构建目录不存在，无法核对一致性: {folder}")
            disk_files: dict[str, Path] = {}
            for p in folder.rglob("*"):
                if p.is_file():
                    arc = f"COZONE/{p.relative_to(folder).as_posix()}"
                    disk_files[arc] = p
            verify_no_forbidden_state_files(disk_files.keys(), f"构建目录 ({folder})", allow_qt_v8_bin=True)
            if set(disk_files.keys()) != names:
                only_disk = sorted(set(disk_files.keys()) - names)[:5]
                only_zip = sorted(names - set(disk_files.keys()))[:5]
                raise ReleaseGateError(
                    f"构建目录与 ZIP 条目不一致: only_disk={only_disk}, only_zip={only_zip}"
                )
            for info in infos:
                dp = disk_files[info.filename]
                if dp.stat().st_size != info.file_size:
                    raise ReleaseGateError(
                        f"构建目录与 ZIP 文件大小不一致: {info.filename} ({dp.stat().st_size} != {info.file_size})"
                    )
            # Hash spot-check on key executable & docs for byte-level parity
            for key_arc in required_members:
                disk_digest = hashlib.sha256(disk_files[key_arc].read_bytes()).hexdigest()
                zip_digest = hashlib.sha256(zf.read(key_arc)).hexdigest()
                if disk_digest != zip_digest:
                    raise ReleaseGateError(f"构建目录与 ZIP 关键文件哈希不一致: {key_arc}")

    return {
        "zip": str(zip_path),
        "sha256": sha256_file(zip_path),
        "entries": len(infos),
        "strict_payload_checked": enforce_runtime,
        "runtime_executables": runtime_executables,
        "forbidden_state_hits": 0,
        "forbidden_disclosure_hits": 0,
    }


def verify_manifest_with_app_updater(
    manifest_path: Path,
    *,
    release_dir: Path,
    version: str,
    variants: Sequence[str],
    max_setup_mb: float | None = None,
) -> dict[str, str]:
    """Parse ``manifest_path`` using ``cozone.core.app_updater`` and verify exact version/variant hashes."""
    ver = validate_version_str(version)
    if max_setup_mb is not None and float(max_setup_mb) <= 0:
        raise ReleaseGateError(f"--max-setup-mb 必须为正数，收到: {max_setup_mb!r}")
    if _version_tuple(ver) >= (1, 0, 9):
        verify_no_windows_zip_packages(
            release_dir,
            allow_historical_before=(1, 0, 9),
            context=f"Windows 发行目录 ({release_dir})",
        )
    if not manifest_path.is_file():
        raise ReleaseGateError(f"缺少校验清单文件: {manifest_path}")

    raw_text = manifest_path.read_text(encoding="utf-8")
    check_forbidden_disclosure(raw_text, manifest_path.name)
    non_empty_lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
    seen_lower: set[str] = set()
    for ln in non_empty_lines:
        m = app_updater._SHA256_LINE_RE.match(ln)
        if not m:
            raise ReleaseGateError(f"校验清单存在无法被更新器解析的行 ({manifest_path.name}): {ln!r}")
        bname = os.path.basename(m.group(2).strip().replace("\\", "/")).lower()
        if not bname or bname in seen_lower:
            raise ReleaseGateError(f"校验清单存在重复或非法文件名 ({manifest_path.name}): {ln!r}")
        seen_lower.add(bname)

    parsed = app_updater._parse_sha256sums(raw_text)
    if not parsed:
        raise ReleaseGateError(f"校验清单为空或无法被更新器解析: {manifest_path}")

    norm_variants: list[str] = []
    for v in variants:
        vl = str(v).strip().lower()
        if vl not in ("full", "lite"):
            raise ReleaseGateError(f"未知包型: {v!r}")
        if vl not in norm_variants:
            norm_variants.append(vl)
    if not norm_variants:
        raise ReleaseGateError("至少需要指定一个构建包型（full / lite）")

    expected_names = [expected_windows_name(ver, v) for v in norm_variants]
    expected_lower_map = {n.lower(): n for n in expected_names}
    for name in expected_names:
        if not (parsed.get(name) or parsed.get(name.lower())):
            raise ReleaseGateError(f"校验清单 {manifest_path.name} 漏项或版本过期，未找到 {name}")
    extra = sorted(seen_lower - set(expected_lower_map.keys()))
    if extra:
        raise ReleaseGateError(
            f"校验清单 {manifest_path.name} 含有非本轮实际包型或过期版本条目: {extra}"
        )

    verified_hashes: dict[str, str] = {}
    mock_assets: list[dict[str, object]] = [
        {
            "name": manifest_path.name,
            "size": manifest_path.stat().st_size,
            "browser_download_url": f"https://github.com/{app_updater.GITHUB_REPO}/releases/download/v{ver}/{manifest_path.name}",
        }
    ]
    for v, name in zip(norm_variants, expected_names):
        zpath = release_dir / name
        if not zpath.is_file():
            raise ReleaseGateError(f"清单引用的发行包不存在: {zpath}")
        if name.endswith(".exe"):
            _check_installer(zpath)
            if max_setup_mb is not None:
                verify_setup_size_limit(zpath, max_setup_mb)
        actual = sha256_file(zpath)
        recorded = (parsed.get(name) or parsed[name.lower()]).lower()
        if actual != recorded:
            raise ReleaseGateError(
                f"SHA-256 哈希不匹配 ({name}): 清单={recorded}，实际={actual}"
            )
        verified_hashes[name] = actual
        mock_assets.append(
            {
                "name": name,
                "size": zpath.stat().st_size,
                "browser_download_url": f"https://github.com/{app_updater.GITHUB_REPO}/releases/download/v{ver}/{name}",
            }
        )

    # Older ZIP fixtures are archival hash checks only. They are not offered to the current updater.
    if _version_tuple(ver) < (1, 0, 9):
        return verified_hashes

    # Round-trip through app_updater._build_release_info on win32/AMD64
    rel_info = app_updater._build_release_info(
        tag_name=f"v{ver}",
        html_url=f"https://github.com/{app_updater.GITHUB_REPO}/releases/tag/v{ver}",
        body=f"COZONE v{ver}",
        published_at="2026-12-13T00:00:00Z",
        assets=mock_assets,
        current_version="0.0.1",
        current_variant="full",
        sys_platform="win32",
        machine="AMD64",
    )
    if not rel_info.sha256_url.endswith(f"/{manifest_path.name}"):
        raise ReleaseGateError(f"更新器未选中校验清单 {manifest_path.name}: {rel_info.sha256_url!r}")
    if "full" in norm_variants and rel_info.full_asset_name != expected_windows_name(ver, "full"):
        raise ReleaseGateError(f"更新器未解析出完整版资产: {rel_info.full_asset_name!r}")
    if "lite" in norm_variants:
        if rel_info.lite_asset_name != expected_zip_name(ver, "lite"):
            raise ReleaseGateError(f"更新器未解析出精简版资产: {rel_info.lite_asset_name!r}")
    else:
        if rel_info.lite_asset_name:
            raise ReleaseGateError(f"未构建 lite 包型但更新器解析出 lite 资产: {rel_info.lite_asset_name!r}")

    return verified_hashes


def verify_macos_manifest(
    manifest_path: Path,
    *,
    release_dir: Path,
    version: str,
    arches: Sequence[str] = ("arm64", "x86_64"),
    variants: Sequence[str] = ("full",),
) -> dict[str, str]:
    """Verify ``SHA256SUMS-macos*.txt`` and ``.dmg`` artifacts through ``cozone.core.app_updater``."""
    ver = validate_version_str(version)
    if not manifest_path.is_file():
        raise ReleaseGateError(f"缺少 macOS 校验清单文件: {manifest_path}")

    raw_text = manifest_path.read_text(encoding="utf-8")
    check_forbidden_disclosure(raw_text, manifest_path.name)
    non_empty_lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
    seen_lower: set[str] = set()
    for ln in non_empty_lines:
        m = app_updater._SHA256_LINE_RE.match(ln)
        if not m:
            raise ReleaseGateError(f"macOS 校验清单含非法行 ({manifest_path.name}): {ln!r}")
        bname = os.path.basename(m.group(2).strip().replace("\\", "/")).lower()
        if not bname or bname in seen_lower:
            raise ReleaseGateError(f"macOS 校验清单含重复或非法文件名 ({manifest_path.name}): {ln!r}")
        seen_lower.add(bname)

    parsed = app_updater._parse_sha256sums(raw_text)
    if not parsed:
        raise ReleaseGateError(f"macOS 校验清单为空或无法解析: {manifest_path}")

    norm_arches: list[str] = []
    for a in arches:
        na = app_updater.normalize_macos_arch(a)
        if na not in ("arm64", "x86_64"):
            raise ReleaseGateError(f"未知 macOS 架构: {a!r}")
        if na not in norm_arches:
            norm_arches.append(na)
    norm_variants: list[str] = []
    for v in variants:
        vl = str(v).strip().lower()
        if vl not in ("full", "lite"):
            raise ReleaseGateError(f"未知包型: {v!r}")
        if vl not in norm_variants:
            norm_variants.append(vl)
    if not norm_arches or not norm_variants:
        raise ReleaseGateError("至少需要指定一个 macOS 架构与包型")

    expected_names = [expected_macos_name(ver, a, v) for a in norm_arches for v in norm_variants]
    expected_lower = {n.lower() for n in expected_names}
    for name in expected_names:
        if not (parsed.get(name) or parsed.get(name.lower())):
            raise ReleaseGateError(f"macOS 校验清单 {manifest_path.name} 漏项或版本过期，未找到 {name}")
    extra = sorted(seen_lower - expected_lower)
    if extra:
        raise ReleaseGateError(f"macOS 校验清单 {manifest_path.name} 含多余或过期条目: {extra}")

    verified_hashes: dict[str, str] = {}
    mock_assets: list[dict[str, object]] = [
        {
            "name": manifest_path.name,
            "size": manifest_path.stat().st_size,
            "browser_download_url": f"https://github.com/{app_updater.GITHUB_REPO}/releases/download/v{ver}/{manifest_path.name}",
        }
    ]
    for name in expected_names:
        dpath = release_dir / name
        if not dpath.is_file() or dpath.stat().st_size <= 0:
            raise ReleaseGateError(f"macOS 清单引用的 DMG 不存在或为空: {dpath}")
        actual = sha256_file(dpath)
        recorded = (parsed.get(name) or parsed[name.lower()]).lower()
        if actual != recorded:
            raise ReleaseGateError(f"macOS SHA-256 哈希不匹配 ({name}): 清单={recorded}，实际={actual}")
        verified_hashes[name] = actual
        mock_assets.append(
            {
                "name": name,
                "size": dpath.stat().st_size,
                "browser_download_url": f"https://github.com/{app_updater.GITHUB_REPO}/releases/download/v{ver}/{name}",
            }
        )

    for arch in norm_arches:
        rel_info = app_updater._build_release_info(
            tag_name=f"v{ver}",
            html_url=f"https://github.com/{app_updater.GITHUB_REPO}/releases/tag/v{ver}",
            body=f"COZONE v{ver}",
            published_at="2026-12-13T00:00:00Z",
            assets=mock_assets,
            current_version="0.0.1",
            current_variant="full",
            sys_platform="darwin",
            machine=arch,
        )
        if not rel_info.sha256_url.endswith(f"/{manifest_path.name}"):
            raise ReleaseGateError(f"macOS 更新器未选中校验清单 {manifest_path.name}: {rel_info.sha256_url!r}")
        if "full" in norm_variants and rel_info.full_asset_name != expected_macos_name(ver, arch, "full"):
            raise ReleaseGateError(f"macOS ({arch}) 更新器未解析出完整版 DMG: {rel_info.full_asset_name!r}")
        if "lite" in norm_variants and rel_info.lite_asset_name != expected_macos_name(ver, arch, "lite"):
            raise ReleaseGateError(f"macOS ({arch}) 更新器未解析出精简版 DMG: {rel_info.lite_asset_name!r}")

    return verified_hashes


def write_release_manifest(
    out_root: Path,
    version: str,
    variants: Sequence[str],
    *,
    tag: str = "",
    strict_payload: bool | None = None,
    check_pyz_retired: bool = False,
    spec_path: Path | None = None,
    max_setup_mb: float | None = None,
) -> dict[str, object]:
    """Generate ``release/SHA256SUMS-win64.txt`` for the built variants without deleting historical archives."""
    ver = validate_version_str(version)
    root = out_root.resolve()
    root_pkg_ver = _read_repo_package_version(root)
    if root_pkg_ver is not None and root_pkg_ver != ver:
        raise ReleaseGateError(
            f"cozone.__version__ ({root_pkg_ver!r}) 与清单目标版本 ({ver!r}) 不一致"
        )
    release_dir = root / "release"
    if not release_dir.is_dir():
        raise ReleaseGateError(f"release 目录不存在: {release_dir}")

    norm_variants: list[str] = []
    for v in variants:
        vl = str(v).strip().lower()
        if vl not in ("full", "lite"):
            raise ReleaseGateError(f"未知包型: {v!r}")
        if vl not in norm_variants:
            norm_variants.append(vl)
    if not norm_variants:
        raise ReleaseGateError("至少需要指定一个 --variant")

    # Snapshot existing historical packages to guarantee none are deleted.
    existing_zips_before = {p.name for p in release_dir.glob("*.zip") if p.is_file()}

    if _version_tuple(ver) >= (1, 0, 9):
        if norm_variants != ["full"] or (tag and not re.fullmatch("[A-Za-z0-9_-]+", tag)):
            raise ReleaseGateError("Windows 向导安装程序仅支持 full 包型及有效构建标签")
        verify_no_windows_zip_packages(
            release_dir,
            allow_historical_before=(1, 0, 9),
            context=f"Windows 发行目录 ({release_dir})",
        )
        setup_name = expected_windows_name(ver)
        setup = release_dir / setup_name
        _check_installer(setup)
        folder = root / ("dist-full" + ("-" + tag if tag else "")) / "COZONE"
        files = _installer_payload(folder, ver)
        pyz_check: dict[str, object] | None = None
        if check_pyz_retired:
            pyz_check = verify_pyz_no_retired_modules(folder / "COZONE.exe", spec_path=spec_path)
        digest = sha256_file(setup)
        manifest = release_dir / WIN_MANIFEST_NAME
        manifest.write_text(f"{digest}  {setup_name}\n", encoding="utf-8", newline="\n")
        verified = verify_manifest_with_app_updater(
            manifest,
            release_dir=release_dir,
            version=ver,
            variants=norm_variants,
            max_setup_mb=max_setup_mb,
        )
        _write_json_report(
            root / "installer-build.json",
            {
                "version": ver,
                "installer": setup_name,
                "sha256": digest,
                "tag": tag,
                "files": files,
            },
        )
        existing_zips_after = {p.name for p in release_dir.glob("*.zip") if p.is_file()}
        if not existing_zips_before.issubset(existing_zips_after):
            deleted = sorted(existing_zips_before - existing_zips_after)
            raise ReleaseGateError(f"严禁删除历史发行包，检测到文件丢失: {deleted}")
        result_obj: dict[str, object] = {
            "version": ver,
            "manifest": str(manifest),
            "installer": setup_name,
            "hashes": verified,
            "installer_files": len(files),
            "preserved_release_zips": len(existing_zips_after),
            "forbidden_state_hits": 0,
            "forbidden_disclosure_hits": 0,
        }
        if max_setup_mb is not None:
            result_obj["installer_size_mb"] = round(setup.stat().st_size / (1024.0 * 1024.0), 2)
            result_obj["max_setup_mb"] = round(float(max_setup_mb), 2)
        if pyz_check is not None:
            result_obj["pyz_retired_check"] = pyz_check
        return result_obj

    suffix = f"-{tag}" if tag else ""
    lines: list[str] = []
    details: list[dict[str, object]] = []
    for v in norm_variants:
        zname = expected_zip_name(ver, v)
        zpath = release_dir / zname
        dist_dir = root / f"dist-{v}{suffix}" / "COZONE"
        info = verify_zip_archive_and_folder_parity(
            zpath,
            ver,
            dist_folder=dist_dir if dist_dir.exists() else None,
            strict_payload=strict_payload,
        )
        lines.append(f"{info['sha256']}  {zname}")
        details.append(info)

    manifest_path = release_dir / WIN_MANIFEST_NAME
    manifest_path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")

    verified = verify_manifest_with_app_updater(
        manifest_path,
        release_dir=release_dir,
        version=ver,
        variants=norm_variants,
    )

    existing_zips_after = {p.name for p in release_dir.glob("*.zip") if p.is_file()}
    if not existing_zips_before.issubset(existing_zips_after):
        deleted = sorted(existing_zips_before - existing_zips_after)
        raise ReleaseGateError(f"严禁删除历史发行包，检测到文件丢失: {deleted}")

    return {
        "version": ver,
        "manifest": str(manifest_path),
        "hashes": verified,
        "archives": details,
        "preserved_release_zips": len(existing_zips_after),
    }


def read_windows_shortcut(lnk_path: Path) -> dict[str, str]:
    """Read back a Windows ``.lnk`` shortcut via PowerShell WScript.Shell COM (Unicode-path safe)."""
    if not lnk_path.is_file():
        raise ReleaseGateError(f"桌面快捷方式不存在: {lnk_path}")
    ps_code = (
        "$ErrorActionPreference = 'Stop'; "
        "[Console]::OutputEncoding = [Text.Encoding]::UTF8; "
        "$base = [IO.Path]::GetTempPath(); "
        "if ($base -notmatch '^[\\x20-\\x7e]+$') { $base = Join-Path $env:SystemRoot 'Temp' }; "
        "$tmp = Join-Path $base ('cozone-rg-' + [Guid]::NewGuid().ToString('N') + '.lnk'); "
        "Copy-Item -LiteralPath $env:CZ_LNK_PATH -Destination $tmp -Force; "
        "try { "
        "$sh = New-Object -ComObject WScript.Shell; "
        "$sc = $sh.CreateShortcut($tmp); "
        "@{ target = [string]$sc.TargetPath; workdir = [string]$sc.WorkingDirectory; args = [string]$sc.Arguments } "
        "| ConvertTo-Json -Compress "
        "} finally { if (Test-Path -LiteralPath $tmp) { Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue } }"
    )
    env = os.environ.copy()
    env["CZ_LNK_PATH"] = str(lnk_path.resolve())
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_code],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=30,
        check=False,
    )
    if proc.returncode != 0:
        raise ReleaseGateError(f"读取快捷方式失败 ({lnk_path}): {proc.stderr.strip() or proc.stdout.strip()}")
    try:
        data = json.loads(proc.stdout.strip())
    except json.JSONDecodeError as exc:
        raise ReleaseGateError(f"解析快捷方式 JSON 失败 ({lnk_path}): {proc.stdout!r}") from exc
    return {
        "target": str(data.get("target") or ""),
        "workdir": str(data.get("workdir") or ""),
        "args": str(data.get("args") or ""),
    }


def _verify_pack_sidecars(
    pdir: Path,
    ver: str,
    full_name: str,
    full_zip_sha: str,
    release_hashes: dict[str, str],
) -> list[str]:
    """Validate optional sidecar .sha256, SHA256SUMS-win64.txt, and 测试说明-v<ver>.txt files."""
    verified: list[str] = []

    # 1. *.sha256 sidecars
    for sc in sorted(pdir.glob("*.sha256")):
        if not sc.is_file():
            continue
        raw = sc.read_text(encoding="utf-8")
        check_forbidden_disclosure(raw, f"pack_dir:{sc.name}")
        lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
        if not lines:
            raise ReleaseGateError(f"校验 sidecar 为空: {sc.name}")
        if len(lines) == 1 and _BARE_SHA256_RE.fullmatch(lines[0]):
            target_name = sc.name[: -len(".sha256")]
            entries = [(lines[0].lower(), target_name)]
        else:
            entries = []
            for ln in lines:
                m = app_updater._SHA256_LINE_RE.match(ln)
                if not m:
                    raise ReleaseGateError(f"校验 sidecar 含非法行 ({sc.name}): {ln!r}")
                tname = os.path.basename(m.group(2).strip().replace("\\", "/"))
                if not tname:
                    raise ReleaseGateError(f"校验 sidecar 缺少目标文件名 ({sc.name}): {ln!r}")
                entries.append((m.group(1).lower(), tname))
        for expected_digest, target_name in entries:
            target_path = (pdir / target_name).resolve()
            try:
                target_path.relative_to(pdir)
            except ValueError as exc:
                raise ReleaseGateError(f"校验 sidecar 目标路径越界 ({sc.name}): {target_name}") from exc
            if not target_path.is_file():
                raise ReleaseGateError(f"校验 sidecar 引用的目标文件不存在 ({sc.name}): {target_name}")
            actual = sha256_file(target_path)
            if actual != expected_digest:
                raise ReleaseGateError(
                    f"校验 sidecar 哈希不匹配 ({sc.name} -> {target_name}): 期望={expected_digest}，实际={actual}"
                )
        verified.append(sc.name)

    # 2. Optional SHA256SUMS-win64.txt sidecar inside pack_dir
    sidecar_win = pdir / WIN_MANIFEST_NAME
    if sidecar_win.is_file():
        raw = sidecar_win.read_text(encoding="utf-8")
        check_forbidden_disclosure(raw, f"pack_dir:{WIN_MANIFEST_NAME}")
        lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
        if not lines:
            raise ReleaseGateError(f"便携包内 {WIN_MANIFEST_NAME} 为空")
        seen_lower: set[str] = set()
        parsed_entries: dict[str, tuple[str, str]] = {}
        for ln in lines:
            m = app_updater._SHA256_LINE_RE.match(ln)
            if not m:
                raise ReleaseGateError(f"便携包内 {WIN_MANIFEST_NAME} 含非法行: {ln!r}")
            fname = os.path.basename(m.group(2).strip().replace("\\", "/"))
            fl = fname.lower()
            if not fl or fl in seen_lower:
                raise ReleaseGateError(f"便携包内 {WIN_MANIFEST_NAME} 含重复或非法项: {ln!r}")
            seen_lower.add(fl)
            parsed_entries[fl] = (fname, m.group(1).lower())

        if full_name.lower() not in parsed_entries:
            raise ReleaseGateError(f"便携包内 {WIN_MANIFEST_NAME} 缺少 {full_name}")
        if parsed_entries[full_name.lower()][1] != full_zip_sha.lower():
            raise ReleaseGateError(
                f"便携包内 {WIN_MANIFEST_NAME} 校验值不匹配 ({full_name}): "
                f"清单={parsed_entries[full_name.lower()][1]}，实际={full_zip_sha}"
            )
        rel_lower = {k.lower(): v.lower() for k, v in release_hashes.items()}
        for fl, (fname, rec_sha) in parsed_entries.items():
            local_file = pdir / fname
            if local_file.is_file():
                actual = sha256_file(local_file)
                if actual != rec_sha:
                    raise ReleaseGateError(
                        f"便携包内 {WIN_MANIFEST_NAME} 哈希不匹配 ({fname}): 清单={rec_sha}，实际={actual}"
                    )
            elif fl in rel_lower:
                if rel_lower[fl] != rec_sha:
                    raise ReleaseGateError(
                        f"便携包内 {WIN_MANIFEST_NAME} 与发布清单不一致 ({fname}): {rec_sha} != {rel_lower[fl]}"
                    )
            else:
                raise ReleaseGateError(f"便携包内 {WIN_MANIFEST_NAME} 引用了不存在的文件: {fname}")
        verified.append(WIN_MANIFEST_NAME)

    # 3. Optional 测试说明-v<ver>.txt sidecar
    ver_guide_name = f"测试说明-v{ver}.txt"
    ver_guide = pdir / ver_guide_name
    if ver_guide.is_file():
        vtxt = ver_guide.read_text(encoding="utf-8")
        if not vtxt.strip():
            raise ReleaseGateError(f"便携包内 {ver_guide_name} 为空")
        if ver not in vtxt:
            raise ReleaseGateError(f"便携包内 {ver_guide_name} 未包含版本号 {ver}")
        check_forbidden_disclosure(vtxt, f"pack_dir:{ver_guide_name}")
        verified.append(ver_guide_name)

    # 4. Optional delivery receipt JSON (交付回执.json)
    receipt_path = pdir / DELIVERY_RECEIPT_NAME
    if receipt_path.is_file():
        receipt_raw = receipt_path.read_text(encoding="utf-8")
        check_forbidden_disclosure(receipt_raw, f"pack_dir:{DELIVERY_RECEIPT_NAME}")
        try:
            receipt_data = json.loads(receipt_raw)
        except json.JSONDecodeError as exc:
            raise ReleaseGateError(f"交付回执 JSON 解析失败 ({DELIVERY_RECEIPT_NAME}): {exc}") from exc
        if not isinstance(receipt_data, dict):
            raise ReleaseGateError(f"交付回执 JSON 顶层必须为对象 ({DELIVERY_RECEIPT_NAME})")
        rec_ver = str(receipt_data.get("version") or "").strip().lstrip("vV")
        if rec_ver and rec_ver != ver:
            raise ReleaseGateError(f"交付回执版本号不匹配: 期望={ver}，实际={rec_ver}")
        rec_sha = str(receipt_data.get("sha256") or "").strip().lower()
        if rec_sha and rec_sha != full_zip_sha.lower():
            raise ReleaseGateError(f"交付回执 SHA-256 不匹配: 期望={full_zip_sha}，实际={rec_sha}")
        if full_name.endswith(".exe"):
            for key in ("files", "archives"):
                val = receipt_data.get(key)
                if isinstance(val, list):
                    for item in val:
                        fname = item.get("file") if isinstance(item, dict) else str(item)
                        if isinstance(fname, str) and fname.lower().endswith(".zip"):
                            raise ReleaseGateError(f"交付回执包含已退役的 ZIP 条目: {fname}")
        verified.append(DELIVERY_RECEIPT_NAME)

    return verified


def verify_delivery_package(
    *,
    version: str,
    source_root: Path,
    pack_dir: Path,
    install_root: Path | None = None,
    desktop_dir: Path | None = None,
    no_install: bool = False,
    variants: Sequence[str] = ("full",),
    strict_payload: bool | None = None,
    companion_sha256: str | None = None,
    max_setup_mb: float | None = None,
    check_pyz_retired: bool = False,
    spec_path: Path | None = None,
) -> dict[str, object]:
    """End-to-end postflight verification of ``release/SHA256SUMS-win64.txt``, portable pack dir, and shortcut."""
    ver = validate_version_str(version)
    if max_setup_mb is not None and float(max_setup_mb) <= 0:
        raise ReleaseGateError(f"--max-setup-mb 必须为正数，收到: {max_setup_mb!r}")
    src_root = source_root.resolve()
    release_dir = src_root / "release"
    win_manifest = release_dir / WIN_MANIFEST_NAME
    release_hashes = verify_manifest_with_app_updater(
        win_manifest,
        release_dir=release_dir,
        version=ver,
        variants=variants,
        max_setup_mb=max_setup_mb,
    )

    pdir = pack_dir.resolve()
    if not pdir.is_dir():
        raise ReleaseGateError(f"桌面便携测试包目录不存在: {pdir}")

    # 0. Unconditionally reject forbidden user-state or secret files anywhere in pack_dir.
    pack_rel_files = [p.relative_to(pdir).as_posix() for p in pdir.rglob("*") if p.is_file()]
    verify_no_forbidden_state_files(pack_rel_files, f"便携测试包目录 ({pdir})", allow_qt_v8_bin=False)

    full_name = expected_windows_name(ver)
    installer = full_name.endswith(".exe")
    pack_sums = pdir / PACK_MANIFEST_NAME
    pack_guide_txt = pdir / "测试说明.txt"
    pack_ext_md = pdir / "外测说明.md"
    expected_comp_sha = str(companion_sha256 if companion_sha256 is not None else COMPANION_SHA256).strip().lower()
    runtime_executables: dict[str, str] = {}
    pyz_retired_check: dict[str, object] | None = None
    if installer:
        verify_no_windows_zip_packages(pdir, allow_historical_before=None, context=f"桌面安装包目录 ({pdir})")
        for req in (pdir / full_name, pack_sums, pack_guide_txt, pack_ext_md):
            if not req.is_file():
                raise ReleaseGateError(f"向导安装目录缺少必选文件: {req}")
        _check_installer(pdir / full_name)
        if max_setup_mb is not None:
            verify_setup_size_limit(pdir / full_name, max_setup_mb)
        setup_size_bytes = (pdir / full_name).stat().st_size
        digest = sha256_file(pdir / full_name)
        if digest != release_hashes[full_name]:
            raise ReleaseGateError("桌面安装包与构建清单 SHA-256 不一致")
        try:
            recorded = json.loads((src_root / "installer-build.json").read_text(encoding="utf-8"))
        except (ValueError, OSError) as exc:
            raise ReleaseGateError(f"安装器构建记录无效: {exc}") from exc
        if (recorded.get("sha256"), recorded.get("version"), recorded.get("installer")) != (digest, ver, full_name):
            raise ReleaseGateError("安装程序与构建记录不一致")
        tag = recorded.get("tag", "")
        if tag and not re.fullmatch("[A-Za-z0-9_-]+", tag):
            raise ReleaseGateError("构建标签无效")
        source = src_root / ("dist-full" + ("-" + tag if tag else "")) / "COZONE"
        payload = _installer_payload(source, ver)
        if payload != recorded.get("files"):
            raise ReleaseGateError("安装器输入目录与构建时文件摘要不一致")
        if check_pyz_retired:
            pyz_retired_check = verify_pyz_no_retired_modules(source / "COZONE.exe", spec_path=spec_path)
        runtime_executables = verify_runtime_executables(["COZONE/" + rel for rel in payload])
        expected_pack_entries = {full_name: digest}
    else:
        pack_full_zip = pdir / full_name
        pack_companion = pdir / COMPANION_NAME
        for req in (pack_full_zip, pack_companion, pack_sums, pack_guide_txt, pack_ext_md):
            if not req.is_file():
                raise ReleaseGateError(f"桌面便携测试包目录缺少必选文件: {req}")
        if sha256_file(pack_companion) != expected_comp_sha:
            raise ReleaseGateError("GPL 源码附件 SHA-256 不匹配")
        zip_info = verify_zip_archive_and_folder_parity(pack_full_zip, ver, strict_payload=strict_payload)
        digest = str(zip_info["sha256"])
        if digest != release_hashes[full_name]:
            raise ReleaseGateError("桌面测试包 ZIP 与构建发布清单 SHA-256 不一致")
        expected_pack_entries = {full_name: digest, COMPANION_NAME: expected_comp_sha}

    # 3. Parse pack SHA256SUMS.txt using app_updater._parse_sha256sums
    pack_sums_raw = pack_sums.read_text(encoding="utf-8")
    pack_lines = [ln.strip() for ln in pack_sums_raw.splitlines() if ln.strip()]
    seen_pack_lower: set[str] = set()
    for ln in pack_lines:
        m = app_updater._SHA256_LINE_RE.match(ln)
        if not m:
            raise ReleaseGateError(f"便携包 SHA256SUMS.txt 含非法行: {ln!r}")
        bname = os.path.basename(m.group(2).strip().replace("\\", "/")).lower()
        if not bname or bname in seen_pack_lower:
            raise ReleaseGateError(f"便携包 SHA256SUMS.txt 含重复项: {ln!r}")
        seen_pack_lower.add(bname)
    parsed_pack = app_updater._parse_sha256sums(pack_sums_raw)

    expected_pack_lower = {k.lower(): k for k in expected_pack_entries}
    if seen_pack_lower != set(expected_pack_lower.keys()):
        raise ReleaseGateError(
            f"便携包 SHA256SUMS.txt 条目不完整或含多余项: 实际={sorted(seen_pack_lower)}，期望={sorted(expected_pack_lower.keys())}"
        )
    for fname, exp_sha in expected_pack_entries.items():
        rec_sha = parsed_pack.get(fname) or parsed_pack.get(fname.lower()) or ""
        if rec_sha.lower() != exp_sha.lower():
            raise ReleaseGateError(
                f"便携包 SHA256SUMS.txt 校验值不匹配 ({fname}): 清单={rec_sha}，实际={exp_sha}"
            )

    # 4. Verify standalone external test docs & guides in pack_dir (content, links, zero forbidden disclosure)
    ext_txt = pack_ext_md.read_text(encoding="utf-8")
    verify_external_test_doc_content(ext_txt, ver)
    broken_pack_links = find_broken_markdown_links(pdir, [pack_ext_md])
    if broken_pack_links:
        raise ReleaseGateError(f"桌面便携测试包 外测说明.md 含有悬空本地链接: {broken_pack_links}")

    guide_txt = pack_guide_txt.read_text(encoding="utf-8")
    if installer:
        for kw in ("COZONE", ver, full_name, "SHA256SUMS.txt"):
            if kw not in guide_txt:
                raise ReleaseGateError(f"测试说明.txt 缺少必要说明项: {kw}")
        for retired_zip in (f"COZONE-win64-v{ver}.zip", f"COZONE-win64-lite-v{ver}.zip"):
            if retired_zip in guide_txt:
                raise ReleaseGateError(f"测试说明.txt 仍残留已退役的 Windows ZIP 包名: {retired_zip}")
    else:
        for kw in (f"COZONE v{ver}", full_name, "Start-COZONE-Test.cmd", "SHA256SUMS.txt", COMPANION_NAME):
            if kw not in guide_txt:
                raise ReleaseGateError(f"测试说明.txt 缺少必要说明项: {kw}")
    check_forbidden_disclosure(guide_txt, "pack_dir:测试说明.txt")

    # Scan any remaining .md / .txt / .json guides and receipts inside pack_dir for forbidden disclosure terms.
    for rel in sorted(pack_rel_files):
        rl = rel.lower()
        if rl.endswith((".md", ".txt", ".json")) and rl not in ("外测说明.md", "测试说明.txt"):
            doc_p = pdir / rel
            check_forbidden_disclosure(doc_p.read_text(encoding="utf-8", errors="replace"), f"pack_dir:{rel}")

    # 5. Validate optional sidecars (.sha256, SHA256SUMS-win64.txt, 测试说明-v<ver>.txt)
    sidecars_verified = _verify_pack_sidecars(
        pdir,
        ver,
        full_name,
        digest,
        release_hashes,
    )

    shortcut_info: dict[str, str] | None = None
    if not no_install:
        if install_root is None or desktop_dir is None:
            raise ReleaseGateError("启用安装校验时必须提供 --install-root 与 --desktop-dir")
        expected_dir = (install_root.resolve() / "COZONE")
        expected_exe = expected_dir / "COZONE.exe"
        if not expected_exe.is_file():
            raise ReleaseGateError(f"目标安装目录缺少主程序: {expected_exe}")
        if installer:
            for rel, required_hash in payload.items():
                dest = expected_dir / rel
                if not dest.is_file() or sha256_file(dest) != required_hash:
                    raise ReleaseGateError(f"安装文件缺失或与构建摘要不匹配: {rel}")
            companion = expected_dir / "licenses" / COMPANION_NAME
            if not companion.is_file() or sha256_file(companion) != expected_comp_sha:
                raise ReleaseGateError("已安装 GPL 源码附件缺失或 SHA-256 不匹配")
        lnk = desktop_dir.resolve() / "COZONE 最新版.lnk"
        shortcut_info = read_windows_shortcut(lnk)
        if os.path.normcase(os.path.normpath(shortcut_info["target"])) != os.path.normcase(
            os.path.normpath(str(expected_exe))
        ):
            raise ReleaseGateError(
                f"桌面快捷方式 TargetPath 错误: 实际={shortcut_info['target']!r}，期望={str(expected_exe)!r}"
            )
        if os.path.normcase(os.path.normpath(shortcut_info["workdir"])) != os.path.normcase(
            os.path.normpath(str(expected_dir))
        ):
            raise ReleaseGateError(
                f"桌面快捷方式 WorkingDirectory 错误: 实际={shortcut_info['workdir']!r}，期望={str(expected_dir)!r}"
            )
        if shortcut_info["args"].strip():
            raise ReleaseGateError(f"桌面快捷方式不应带额外启动参数: {shortcut_info['args']!r}")

    if installer:
        out_res: dict[str, object] = {
            "ok": True,
            "verified_at": datetime.now(timezone.utc).isoformat(),
            "version": ver,
            "pack_dir": str(pdir),
            "installer": full_name,
            "installer_sha256": digest,
            "installer_size_bytes": setup_size_bytes,
            "installer_size_mb": round(setup_size_bytes / (1024.0 * 1024.0), 2),
            "max_setup_mb": round(float(max_setup_mb), 2) if max_setup_mb is not None else None,
            "installer_files": len(payload),
            "strict_payload_checked": True,
            "runtime_executables": runtime_executables,
            "forbidden_state_hits": 0,
            "forbidden_disclosure_hits": 0,
            "sidecars_verified": sidecars_verified,
            "shortcut": shortcut_info,
        }
        if pyz_retired_check is not None:
            out_res["pyz_retired_check"] = pyz_retired_check
        return out_res
    return {
        "ok": True,
        "verified_at": datetime.now(timezone.utc).isoformat(),
        "version": ver,
        "pack_dir": str(pdir),
        "full_zip_sha256": zip_info["sha256"],
        "zip_entries": zip_info["entries"],
        "strict_payload_checked": zip_info["strict_payload_checked"],
        "runtime_executables": zip_info["runtime_executables"],
        "forbidden_state_hits": 0,
        "forbidden_disclosure_hits": 0,
        "sidecars_verified": sidecars_verified,
        "shortcut": shortcut_info,
    }


def _create_windows_shortcut(lnk_path: Path, target: Path, workdir: Path, args: str = "") -> None:
    ps_code = (
        "$ErrorActionPreference = 'Stop'; "
        "$base = [IO.Path]::GetTempPath(); "
        "if ($base -notmatch '^[\\x20-\\x7e]+$') { $base = Join-Path $env:SystemRoot 'Temp' }; "
        "$tmp = Join-Path $base ('cozone-rg-' + [Guid]::NewGuid().ToString('N') + '.lnk'); "
        "try { "
        "$sh = New-Object -ComObject WScript.Shell; "
        "$sc = $sh.CreateShortcut($tmp); "
        "$sc.TargetPath = $env:CZ_LNK_TGT; "
        "$sc.WorkingDirectory = $env:CZ_LNK_WD; "
        "$sc.Arguments = [string]$env:CZ_LNK_ARGS; "
        "$sc.Save(); "
        "Move-Item -LiteralPath $tmp -Destination $env:CZ_LNK_OUT -Force "
        "} finally { if (Test-Path -LiteralPath $tmp) { Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue } }"
    )
    env = os.environ.copy()
    env["CZ_LNK_OUT"] = str(lnk_path)
    env["CZ_LNK_TGT"] = str(target)
    env["CZ_LNK_WD"] = str(workdir)
    env["CZ_LNK_ARGS"] = args
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_code],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=30,
        check=False,
    )
    if proc.returncode != 0:
        raise ReleaseGateError(f"自检创建临时快捷方式失败: {proc.stderr.strip() or proc.stdout.strip()}")


def run_self_test(version: str | None = None) -> dict[str, object]:
    """Run isolated temp-dir positive & negative assertions covering every Windows Setup EXE release_gate invariant."""
    ver = validate_version_str(version if version is not None else cozone.__version__)
    if _version_tuple(ver) < (1, 0, 9):
        raise ReleaseGateError(f"Windows Setup EXE 单轨门禁自检要求版本 >= 1.0.9，收到: {ver}")
    setup_name = expected_windows_name(ver, "full")
    cases: list[dict[str, object]] = []

    def _expect_fail(name: str, fn) -> None:
        try:
            fn()
        except ReleaseGateError as exc:
            cases.append({"name": name, "passed": True, "caught": str(exc)})
            return
        raise ReleaseGateError(f"self-test 负向用例未拦截异常: {name}")

    with tempfile.TemporaryDirectory(prefix="cozone-release-gate-selftest-") as tmp_raw:
        root = Path(tmp_raw)
        src_root = root / "source"
        rel_dir = src_root / "release"
        rel_dir.mkdir(parents=True)
        dist_dir = src_root / "dist-full" / "COZONE"
        dist_dir.mkdir(parents=True)
        pack_dir = root / "pack" / f"v{ver}"
        pack_dir.mkdir(parents=True)
        install_root = root / "programs"
        installed_dir = install_root / "COZONE"
        desktop_dir = root / "desktop"
        desktop_dir.mkdir(parents=True)

        clean_readme = (
            f"# COZONE v{ver}（Windows / macOS）\n\n"
            f"当前版本：**v{ver}**。\n\n"
            "内置 `obsidian`、`midnight`、`alabaster`、`paper` 四套主题。\n\n"
            "### 五大主工作台\n"
            "- **影院**（`Ctrl+Shift+1`）\n"
            "- **直播**（`Ctrl+Shift+2`）\n"
            "- **音乐**（`Ctrl+Shift+3`）\n"
            "- **采集**（`Ctrl+Shift+4`）\n"
            "- **电子书**（`Ctrl+Shift+5`）\n\n"
            "快捷键：`Ctrl+Shift+1 / 2 / 3 / 4 / 5`，隔离启动：`Start-COZONE-Test.cmd` / `--test-profile`。\n"
            f"安装程序：`{setup_name}`。\n\n"
            "## 历史版本记录\n\n### v1.0.0\n\n- 跨平台。\n\n### v0.99.0\n\n- 代理。\n\n### v0.98.0\n\n- 存储。\n"
        )
        clean_ext = (
            f"# COZONE v{ver} 外测说明\n\n"
            f"安装程序：`{setup_name}`，版本 `{ver}` / \"{ver}\"。\n"
            "五大工作台：电子书、`Ctrl+Shift+1 / 2 / 3 / 4 / 5`、`Start-COZONE-Test.cmd`、`--test-profile`。\n"
            "数据安全：`tasks.json` 只读保护、同一目录原子导出。\n"
            "四主题：`obsidian`、`midnight`、`alabaster`、`paper`。\n"
        )

        # Populate synthetic dist-full/COZONE tree
        bundle_files: dict[str, bytes] = {
            "COZONE.exe": _make_minimal_pe_bytes(b"COZONE-SELFTEST-APP"),
            "README.md": clean_readme.encode("utf-8"),
            "外测说明.md": clean_ext.encode("utf-8"),
            "Start-COZONE-Test.cmd": b"@echo off\r\nCOZONE.exe --test-profile\r\n",
            "LICENSE": b"GPL-2.0\n",
            "THIRD_PARTY_NOTICES.md": b"# Notices\n",
            "_internal/cozone_variant.txt": b"full\n",
            "_internal/imageio_ffmpeg/binaries/ffmpeg-win-x86_64-v7.1.exe": _make_minimal_pe_bytes(b"FFMPEG"),
            "_internal/deno/deno.exe": _make_minimal_pe_bytes(b"DENO"),
            "_internal/PySide6/QtWebEngineProcess.exe": _make_minimal_pe_bytes(b"QWEP"),
            "_internal/PySide6/resources/v8_context_snapshot.bin": b"V8SNAP",
        }
        for i in range(4):
            bundle_files[f"_internal/payload_{i}.dat"] = f"p-{i}".encode("utf-8")
        for rel_p, data in bundle_files.items():
            target_f = dist_dir / rel_p
            target_f.parent.mkdir(parents=True, exist_ok=True)
            target_f.write_bytes(data)

        # Seed a pre-1.0.9 historical archive in release/ to prove it stays preserved untouched
        hist_zip = rel_dir / "COZONE-win64-v1.0.3.zip"
        hist_zip.write_bytes(b"historical-pre-109-archive")

        # Write a valid PE Windows Setup EXE and generate official manifest + installer-build.json
        setup_exe = rel_dir / setup_name
        good_pe_bytes = _make_minimal_pe_bytes(b"INNO-SETUP-SELFTEST-PAYLOAD-v" + ver.encode("ascii"))
        setup_exe.write_bytes(good_pe_bytes)
        man_info = write_release_manifest(src_root, ver, ["full"])
        setup_sha = str(man_info["hashes"][setup_name])  # type: ignore[index]
        if hist_zip.read_bytes() != b"historical-pre-109-archive":
            raise ReleaseGateError("self-test 历史 pre-1.0.9 归档未保持完整")

        # Stage desktop delivery pack_dir (strictly ZIP-free)
        shutil.copy2(setup_exe, pack_dir / setup_name)
        good_pack_sums = f"{setup_sha}  {setup_name}\n"
        (pack_dir / PACK_MANIFEST_NAME).write_text(good_pack_sums, encoding="utf-8", newline="\n")
        (pack_dir / "外测说明.md").write_text(clean_ext, encoding="utf-8", newline="\n")
        (pack_dir / "测试说明.txt").write_text(
            f"COZONE v{ver} 向导安装说明\n双击运行 {setup_name} 安装。\n校验清单：SHA256SUMS.txt\n",
            encoding="utf-8",
            newline="\n",
        )
        (pack_dir / f"{setup_name}.sha256").write_text(f"{setup_sha}  {setup_name}\n", encoding="utf-8", newline="\n")
        (pack_dir / WIN_MANIFEST_NAME).write_text(f"{setup_sha}  {setup_name}\n", encoding="utf-8", newline="\n")
        (pack_dir / f"测试说明-v{ver}.txt").write_text(f"COZONE v{ver} 外测要点\n", encoding="utf-8", newline="\n")

        # Simulate installed target directory + embedded GPL source companion under licenses/
        shutil.copytree(dist_dir, installed_dir)
        licenses_dir = installed_dir / "licenses"
        licenses_dir.mkdir(parents=True, exist_ok=True)
        comp_path = licenses_dir / COMPANION_NAME
        with zipfile.ZipFile(comp_path, "w", compression=zipfile.ZIP_DEFLATED) as czf:
            czf.writestr("NOTICE.txt", "selftest companion\n")
        comp_sha = sha256_file(comp_path)

        installed_exe = installed_dir / "COZONE.exe"
        lnk_path = desktop_dir / "COZONE 最新版.lnk"
        _create_windows_shortcut(lnk_path, installed_exe, installed_dir)

        good_receipt = {
            "version": ver,
            "installer": setup_name,
            "sha256": setup_sha,
            "size": len(good_pe_bytes),
            "installed_exe": str(installed_exe),
            "shortcut": str(lnk_path),
            "files": [setup_name, PACK_MANIFEST_NAME, "外测说明.md", "测试说明.txt"],
        }
        receipt_path = pack_dir / DELIVERY_RECEIPT_NAME
        _write_json_report(receipt_path, good_receipt)

        def _verify_all() -> dict[str, object]:
            return verify_delivery_package(
                version=ver,
                source_root=src_root,
                pack_dir=pack_dir,
                install_root=install_root,
                desktop_dir=desktop_dir,
                strict_payload=True,
                companion_sha256=comp_sha,
            )

        # 1. Positive full Setup EXE delivery verification
        pos = _verify_all()
        if not pos.get("ok") or pos.get("forbidden_state_hits") != 0 or pos.get("forbidden_disclosure_hits") != 0:
            raise ReleaseGateError("self-test 正向验证未返回预期结果")
        if DELIVERY_RECEIPT_NAME not in (pos.get("sidecars_verified") or []):  # type: ignore[operator]
            raise ReleaseGateError("self-test 未核验交付回执.json")
        cases.append({"name": "positive_full_delivery", "passed": True})

        # 2. Negative: bad hash in SHA256SUMS.txt
        (pack_dir / PACK_MANIFEST_NAME).write_text(f"{'0' * 64}  {setup_name}\n", encoding="utf-8", newline="\n")
        _expect_fail("negative_bad_hash", _verify_all)
        (pack_dir / PACK_MANIFEST_NAME).write_text(good_pack_sums, encoding="utf-8", newline="\n")

        # 3. Negative: non-PE fake .exe (even when hash matches SHA256SUMS-win64.txt)
        fake_rel_dir = root / "fake_pe_release"
        fake_rel_dir.mkdir(parents=True)
        fake_exe = fake_rel_dir / setup_name
        fake_exe.write_bytes(b"PK\x03\x04NOT-A-PE-BINARY-JUST-A-FAKE-ZIP" + b"\x00" * 64)
        fake_sha = sha256_file(fake_exe)
        fake_man = fake_rel_dir / WIN_MANIFEST_NAME
        fake_man.write_text(f"{fake_sha}  {setup_name}\n", encoding="utf-8", newline="\n")
        _expect_fail(
            "negative_non_pe_installer",
            lambda: verify_manifest_with_app_updater(fake_man, release_dir=fake_rel_dir, version=ver, variants=["full"]),
        )

        # 4. Negative: stray Windows .zip file in desktop delivery directory
        stray_pack_zip = pack_dir / f"COZONE-win64-v{ver}.zip"
        stray_pack_zip.write_bytes(b"PK\x03\x04stray")
        _expect_fail("negative_stray_zip_in_pack_dir", _verify_all)
        stray_pack_zip.unlink()

        # 5. Negative: stray Windows .zip release package in release_dir
        stray_rel_zip = rel_dir / f"COZONE-win64-v{ver}.zip"
        stray_rel_zip.write_bytes(b"PK\x03\x04stray-release")
        _expect_fail("negative_stray_zip_in_release_dir", _verify_all)
        stray_rel_zip.unlink()

        # 5b. Negative: arbitrary non-historical .zip mixed into release_dir
        stray_misc_zip = rel_dir / "arbitrary-mixed-archive.zip"
        stray_misc_zip.write_bytes(b"PK\x03\x04stray-misc")
        _expect_fail("negative_arbitrary_zip_in_release_dir", _verify_all)
        stray_misc_zip.unlink()

        # 6. Negative: missing required file in pack_dir
        ext_backup = (pack_dir / "外测说明.md").read_text(encoding="utf-8")
        (pack_dir / "外测说明.md").unlink()
        _expect_fail("negative_missing_file", _verify_all)
        (pack_dir / "外测说明.md").write_text(ext_backup, encoding="utf-8", newline="\n")

        # 7. Negative: injected forbidden user-state file in pack_dir and in dist-full payload
        bridge_pack = pack_dir / "browser_bridge.json"
        bridge_pack.write_text('{"token":"selftest"}\n', encoding="utf-8")
        _expect_fail("negative_injected_browser_bridge_json", _verify_all)
        bridge_pack.unlink()

        db_payload = dist_dir / "cinema_state.db"
        db_payload.write_bytes(b"SQLite format 3\x00selftest")
        _expect_fail("negative_injected_state_in_payload", lambda: _installer_payload(dist_dir, ver))
        db_payload.unlink()

        # 8. Negative: wrong .lnk shortcut target
        wrong_exe = root / "wrong" / "COZONE.exe"
        wrong_exe.parent.mkdir(parents=True)
        wrong_exe.write_bytes(_make_minimal_pe_bytes(b"WRONG"))
        _create_windows_shortcut(lnk_path, wrong_exe, installed_dir)
        _expect_fail("negative_wrong_lnk", _verify_all)
        _create_windows_shortcut(lnk_path, installed_exe, installed_dir)

        # 9. Negative: forbidden disclosure word in guide sidecar and in delivery receipt
        ver_guide = pack_dir / f"测试说明-v{ver}.txt"
        ver_guide.write_text(f"COZONE v{ver} 隐藏入口 说明\n", encoding="utf-8")
        _expect_fail("negative_forbidden_word", _verify_all)
        ver_guide.write_text(f"COZONE v{ver} 外测要点\n", encoding="utf-8")

        bad_receipt = dict(good_receipt, note="隐藏工作区")
        _write_json_report(receipt_path, bad_receipt)
        _expect_fail("negative_forbidden_word_in_receipt", _verify_all)
        _write_json_report(receipt_path, good_receipt)

        # 10. Negative: installed file drift vs installer-build.json
        orig_exe_bytes = installed_exe.read_bytes()
        installed_exe.write_bytes(orig_exe_bytes + b"DRIFT")
        _expect_fail("negative_installed_file_drift", _verify_all)
        installed_exe.write_bytes(orig_exe_bytes)

        # 11. Setup EXE size ceiling gate (--max-setup-mb positive + negative)
        pos_size = verify_delivery_package(
            version=ver,
            source_root=src_root,
            pack_dir=pack_dir,
            install_root=install_root,
            desktop_dir=desktop_dir,
            strict_payload=True,
            companion_sha256=comp_sha,
            max_setup_mb=330.0,
        )
        if not pos_size.get("ok") or pos_size.get("max_setup_mb") != 330.0:
            raise ReleaseGateError("self-test --max-setup-mb 正向校验未通过")
        cases.append({"name": "positive_setup_size_within_limit", "passed": True})
        _expect_fail(
            "negative_oversized_setup_exe",
            lambda: verify_delivery_package(
                version=ver,
                source_root=src_root,
                pack_dir=pack_dir,
                install_root=install_root,
                desktop_dir=desktop_dir,
                strict_payload=True,
                companion_sha256=comp_sha,
                max_setup_mb=0.0001,
            ),
        )

    return {
        "ok": True,
        "version": ver,
        "installer": setup_name,
        "passed": len(cases),
        "total": len(cases),
        "cases": cases,
    }


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="COZONE release manifest, doc link, and delivery verifier")
    p.add_argument(
        "--self-test",
        action="store_true",
        default=False,
        help="Run isolated positive and negative release gate self-tests",
    )
    p.add_argument(
        "--version",
        default=None,
        help="Target version (major.minor.patch) when running --self-test",
    )
    p.add_argument(
        "--report",
        type=Path,
        default=None,
        help="Write JSON audit report to disk (usable with --self-test or subcommands)",
    )
    sub = p.add_subparsers(dest="cmd", required=False)

    p_docs = sub.add_parser(
        "prepare-docs",
        help="Validate repo docs or copy & validate release documentation in a built bundle folder",
    )
    p_docs.add_argument("--repo", type=Path, default=REPO_ROOT)
    p_docs.add_argument("--bundle", type=Path, default=None)
    p_docs.add_argument("--version", required=True)

    p_man = sub.add_parser("manifest", help="Generate and verify release/SHA256SUMS-win64.txt")
    p_man.add_argument("--root", required=True, type=Path)
    p_man.add_argument("--version", required=True)
    p_man.add_argument("--variant", action="append", dest="variants", default=None)
    p_man.add_argument("--tag", default="")
    p_man.add_argument("--strict-payload", action="store_true", default=False)
    p_man.add_argument("--check-pyz-retired", action="store_true", default=False)
    p_man.add_argument("--spec", type=Path, default=None)
    p_man.add_argument(
        "--max-setup-mb",
        type=float,
        default=None,
        help="Optional maximum allowed size in MiB for Windows Setup EXE (e.g. 495 for v1.4.0-v1.5.0, 510 for v1.1.5-v1.3.0)",
    )

    p_vman = sub.add_parser("verify-manifest", help="Verify existing release/SHA256SUMS-*.txt via app_updater")
    p_vman.add_argument("--root", required=True, type=Path)
    p_vman.add_argument("--version", required=True)
    p_vman.add_argument("--variant", action="append", dest="variants", default=None)
    p_vman.add_argument("--platform", choices=("win64", "macos"), default="win64")
    p_vman.add_argument("--arch", action="append", dest="arches", default=None)
    p_vman.add_argument(
        "--max-setup-mb",
        type=float,
        default=None,
        help="Optional maximum allowed size in MiB for Windows Setup EXE (e.g. 495 for v1.4.0-v1.5.0, 510 for v1.1.5-v1.3.0)",
    )

    p_del = sub.add_parser("verify-delivery", help="Verify delivered desktop package, manifest, and shortcut")
    p_del.add_argument("--version", required=True)
    p_del.add_argument("--source-root", required=True, type=Path)
    p_del.add_argument("--pack-dir", required=True, type=Path)
    p_del.add_argument("--install-root", type=Path, default=None)
    p_del.add_argument("--desktop-dir", type=Path, default=None)
    p_del.add_argument("--no-install", action="store_true")
    p_del.add_argument("--variant", action="append", dest="variants", default=None)
    p_del.add_argument("--strict-payload", action="store_true", default=False)
    p_del.add_argument("--check-pyz-retired", action="store_true", default=False)
    p_del.add_argument("--spec", type=Path, default=None)
    p_del.add_argument(
        "--max-setup-mb",
        type=float,
        default=None,
        help="Optional maximum allowed size in MiB for Windows Setup EXE (e.g. 495 for v1.4.0-v1.5.0, 510 for v1.1.5-v1.3.0)",
    )
    p_del.add_argument("--report", type=Path, default=argparse.SUPPRESS, help="Write full JSON audit report to disk")

    p_pyz = sub.add_parser("check-pyz", help="Verify frozen COZONE.exe or PYZ archive leaks zero retired modules")
    p_pyz.add_argument("--target", required=True, type=Path)
    p_pyz.add_argument("--spec", type=Path, default=None)
    p_pyz.add_argument("--include-dev", action="store_true", default=False)
    p_pyz.add_argument("--report", type=Path, default=argparse.SUPPRESS, help="Write JSON audit report to disk")

    p_win = sub.add_parser("check-windows-only", help="Verify Windows-only GitHub workflows and release doc hygiene")
    p_win.add_argument("--repo", type=Path, default=REPO_ROOT)
    p_win.add_argument("--version", default=None)
    p_win.add_argument("--skip-readme", action="store_true", default=False)
    p_win.add_argument("--report", type=Path, default=argparse.SUPPRESS, help="Write JSON audit report to disk")

    p_st = sub.add_parser("self-test", help="Run isolated positive and negative release gate self-tests")
    p_st.add_argument("--version", default=argparse.SUPPRESS, help="Target version for self-test (e.g. 1.1.0)")
    p_st.add_argument("--report", type=Path, default=argparse.SUPPRESS, help="Write self-test JSON report to disk")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if (args.self_test or getattr(args, "version", None) is not None) and not args.cmd:
        args.cmd = "self-test"
    if not args.cmd:
        parser.error("the following arguments are required: cmd (or --self-test)")
    report_path: Path | None = getattr(args, "report", None)
    try:
        if args.cmd == "prepare-docs":
            if args.bundle is None:
                res = verify_repo_docs(args.repo, args.version)
            else:
                res = prepare_bundle_docs(args.repo, args.bundle, args.version)
        elif args.cmd == "manifest":
            variants = args.variants or ["full"]
            res = write_release_manifest(
                args.root,
                args.version,
                variants,
                tag=args.tag,
                strict_payload=True if args.strict_payload else None,
                check_pyz_retired=bool(args.check_pyz_retired),
                spec_path=args.spec,
                max_setup_mb=args.max_setup_mb,
            )
        elif args.cmd == "verify-manifest":
            variants = args.variants or ["full"]
            rel_dir = args.root.resolve() / "release"
            if args.platform == "macos":
                arches = args.arches or ["arm64", "x86_64"]
                man_file = (
                    rel_dir / f"SHA256SUMS-macos-{arches[0]}.txt"
                    if len(arches) == 1 and (rel_dir / f"SHA256SUMS-macos-{arches[0]}.txt").is_file()
                    else rel_dir / MACOS_MANIFEST_NAME
                )
                hashes = verify_macos_manifest(
                    man_file,
                    release_dir=rel_dir,
                    version=args.version,
                    arches=arches,
                    variants=variants,
                )
            else:
                hashes = verify_manifest_with_app_updater(
                    rel_dir / WIN_MANIFEST_NAME,
                    release_dir=rel_dir,
                    version=args.version,
                    variants=variants,
                    max_setup_mb=args.max_setup_mb,
                )
            res = {"version": validate_version_str(args.version), "platform": args.platform, "hashes": hashes}
            if args.max_setup_mb is not None:
                res["max_setup_mb"] = round(float(args.max_setup_mb), 2)
        elif args.cmd == "verify-delivery":
            variants = args.variants or ["full"]
            res = verify_delivery_package(
                version=args.version,
                source_root=args.source_root,
                pack_dir=args.pack_dir,
                install_root=args.install_root,
                desktop_dir=args.desktop_dir,
                no_install=bool(args.no_install),
                variants=variants,
                strict_payload=True if args.strict_payload else None,
                max_setup_mb=args.max_setup_mb,
                check_pyz_retired=bool(args.check_pyz_retired),
                spec_path=args.spec,
            )
        elif args.cmd == "check-pyz":
            res = verify_pyz_no_retired_modules(
                args.target,
                spec_path=args.spec,
                include_dev=bool(args.include_dev),
            )
        elif args.cmd == "check-windows-only":
            res = verify_windows_only_hygiene(
                args.repo,
                version=args.version,
                check_readme=not bool(args.skip_readme),
            )
        elif args.cmd == "self-test":
            res = run_self_test(version=getattr(args, "version", None))
        else:
            raise ReleaseGateError(f"未知子命令: {args.cmd}")
    except ReleaseGateError as exc:
        if report_path is not None:
            _write_json_report(
                report_path,
                {
                    "ok": False,
                    "cmd": args.cmd,
                    "verified_at": datetime.now(timezone.utc).isoformat(),
                    "error": str(exc),
                },
            )
        print(f"RELEASE_GATE_ERROR: {exc}", file=sys.stderr)
        return 1
    if report_path is not None:
        _write_json_report(report_path, res)
    print(json.dumps(res, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
