"""Unified release manifest, documentation link/version hygiene, and local delivery gate (D01 + D02).

Used by:
- ``build.ps1`` (``prepare-docs`` before zipping, ``manifest`` right after zipping)
- ``deliver.ps1`` & ``build_latest.ps1`` (``verify-manifest`` preflight and ``verify-delivery`` postflight)
- ``tests/test_v104_release.py`` (positive and negative release/delivery validation)
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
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
PACK_MANIFEST_NAME = "SHA256SUMS.txt"

_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")
_MD_LINK_RE = re.compile(r"(!?\[([^\]]*)\])\(([^)]+)\)")
_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")

REQUIRED_THEMES = ("obsidian", "midnight", "alabaster", "paper")
REQUIRED_WORKSPACE_NAMES = ("影院", "直播", "音乐", "采集", "电子书")

FORBIDDEN_DISCLOSURE_RE = re.compile(r"javdb|五击|五次|连点|隐藏入口|隐藏工作区", re.IGNORECASE)
_ALWAYS_FORBIDDEN_README_RE = re.compile(r"五击|五次|隐藏入口|隐藏工作区", re.IGNORECASE)

FORBIDDEN_STATE_EXACT_NAMES = frozenset(
    {
        "password_vault.json",
        "browser_bridge.json",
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
# Legitimate Chromium V8 snapshot binary shipped inside PySide6 QtWebEngine full bundles.
_ALLOWED_BUNDLE_BIN_PATHS = frozenset(
    {
        "cozone/_internal/pyside6/resources/v8_context_snapshot.bin",
        "cozone/_internal/pyside6/resources/v8_context_snapshot.debug.bin",
        "cozone/_internal/pyside6/resources/snapshot_blob.bin",
    }
)
_FFMPEG_EXE_RE = re.compile(r"^ffmpeg(?:[-._].+)?\.exe$", re.IGNORECASE)
_BARE_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_REAL_FULL_ZIP_MIN_BYTES = 10 * 1024 * 1024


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


def external_test_doc_candidates(version: str) -> list[str]:
    """Return candidate filenames in ``docs/`` for ``version`` (most specific first)."""
    ver = validate_version_str(version)
    major, minor, patch = ver.split(".")
    cands = [
        f"v{major}.{minor}.{patch}-external-test.md",
        f"v{major}{minor.zfill(2) if int(major) == 0 else minor}{patch}-external-test.md",
        f"v{major}{minor.zfill(2)}{patch.zfill(2)}-external-test.md",
    ]
    if int(patch) == 0:
        cands.append(f"v{major}{minor.zfill(2)}-external-test.md")
    out: list[str] = []
    for c in cands:
        if c not in out:
            out.append(c)
    return out


def resolve_external_test_doc(repo_root: Path, version: str) -> Path:
    ver = validate_version_str(version)
    docs_dir = repo_root / "docs"
    for name in external_test_doc_candidates(ver):
        cand = docs_dir / name
        if cand.is_file():
            txt = cand.read_text(encoding="utf-8")
            if f"v{ver}" not in txt or ver not in txt:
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
    if f"COZONE-win64-v{ver}.zip" not in current_part:
        raise ReleaseGateError(f"README.md 发行包表缺少 COZONE-win64-v{ver}.zip")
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
        raise ReleaseGateError("README.md 缺少便携隔离启动步骤（Start-COZONE-Test.cmd / --test-profile）")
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
    if f"COZONE-win64-v{ver}.zip" not in text:
        raise ReleaseGateError(f"外测说明未包含完整包名 COZONE-win64-v{ver}.zip")
    if f'"{ver}"' not in text and f"`{ver}`" not in text:
        raise ReleaseGateError(f"外测说明未包含精确版本核对项 {ver}")
    for old_leak in ("确认当前版本显示为 `1.0.0`", 'version` 为 `"1.0.0"`', "版本号（`1.0.0`）"):
        if old_leak in text and ver != "1.0.0":
            raise ReleaseGateError(f"外测说明仍残留旧版 1.0.0 检查要求: {old_leak}")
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
    if str(cozone.__version__).strip() != ver:
        raise ReleaseGateError(
            f"应用内 cozone.__version__ ({cozone.__version__!r}) 与构建目标版本 ({ver!r}) 不一致"
        )
    repo = repo_root.resolve()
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
) -> dict[str, str]:
    """Parse ``manifest_path`` using ``cozone.core.app_updater`` and verify exact version/variant hashes."""
    ver = validate_version_str(version)
    if not manifest_path.is_file():
        raise ReleaseGateError(f"缺少校验清单文件: {manifest_path}")

    raw_text = manifest_path.read_text(encoding="utf-8")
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

    expected_names = [expected_zip_name(ver, v) for v in norm_variants]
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
        actual = sha256_file(zpath)
        recorded = parsed[name].lower()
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
    if "full" in norm_variants and rel_info.full_asset_name != expected_zip_name(ver, "full"):
        raise ReleaseGateError(f"更新器未解析出完整版资产: {rel_info.full_asset_name!r}")
    if "lite" in norm_variants:
        if rel_info.lite_asset_name != expected_zip_name(ver, "lite"):
            raise ReleaseGateError(f"更新器未解析出精简版资产: {rel_info.lite_asset_name!r}")
    else:
        if rel_info.lite_asset_name:
            raise ReleaseGateError(f"未构建 lite 包型但更新器解析出 lite 资产: {rel_info.lite_asset_name!r}")

    return verified_hashes


def write_release_manifest(
    out_root: Path,
    version: str,
    variants: Sequence[str],
    *,
    tag: str = "",
    strict_payload: bool | None = None,
) -> dict[str, object]:
    """Generate ``release/SHA256SUMS-win64.txt`` for the built variants without deleting historical archives."""
    ver = validate_version_str(version)
    if str(cozone.__version__).strip() != ver:
        raise ReleaseGateError(
            f"cozone.__version__ ({cozone.__version__!r}) 与清单目标版本 ({ver!r}) 不一致"
        )
    root = out_root.resolve()
    release_dir = root / "release"
    if not release_dir.is_dir():
        raise ReleaseGateError(f"release 目录不存在: {release_dir}")

    # Snapshot existing historical packages to guarantee none are deleted.
    existing_zips_before = {p.name for p in release_dir.glob("*.zip") if p.is_file()}

    norm_variants: list[str] = []
    for v in variants:
        vl = str(v).strip().lower()
        if vl not in ("full", "lite"):
            raise ReleaseGateError(f"未知包型: {v!r}")
        if vl not in norm_variants:
            norm_variants.append(vl)
    if not norm_variants:
        raise ReleaseGateError("至少需要指定一个 --variant")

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
    """Read back a Windows ``.lnk`` shortcut via PowerShell WScript.Shell COM."""
    if not lnk_path.is_file():
        raise ReleaseGateError(f"桌面快捷方式不存在: {lnk_path}")
    ps_code = (
        "$ErrorActionPreference = 'Stop'; "
        "$sh = New-Object -ComObject WScript.Shell; "
        "$sc = $sh.CreateShortcut($env:CZ_LNK_PATH); "
        "@{ target = [string]$sc.TargetPath; workdir = [string]$sc.WorkingDirectory; args = [string]$sc.Arguments } "
        "| ConvertTo-Json -Compress"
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
) -> dict[str, object]:
    """End-to-end postflight verification of ``release/SHA256SUMS-win64.txt``, portable pack dir, and shortcut."""
    ver = validate_version_str(version)
    src_root = source_root.resolve()
    release_dir = src_root / "release"
    win_manifest = release_dir / WIN_MANIFEST_NAME
    release_hashes = verify_manifest_with_app_updater(
        win_manifest,
        release_dir=release_dir,
        version=ver,
        variants=variants,
    )

    pdir = pack_dir.resolve()
    if not pdir.is_dir():
        raise ReleaseGateError(f"桌面便携测试包目录不存在: {pdir}")

    # 0. Unconditionally reject forbidden user-state or secret files anywhere in pack_dir.
    pack_rel_files = [p.relative_to(pdir).as_posix() for p in pdir.rglob("*") if p.is_file()]
    verify_no_forbidden_state_files(pack_rel_files, f"便携测试包目录 ({pdir})", allow_qt_v8_bin=False)

    full_name = expected_zip_name(ver, "full")
    pack_full_zip = pdir / full_name
    pack_companion = pdir / COMPANION_NAME
    pack_sums = pdir / PACK_MANIFEST_NAME
    pack_guide_txt = pdir / "测试说明.txt"
    pack_ext_md = pdir / "外测说明.md"

    for req in (pack_full_zip, pack_companion, pack_sums, pack_guide_txt, pack_ext_md):
        if not req.is_file():
            raise ReleaseGateError(f"桌面便携测试包目录缺少必选文件: {req}")

    # 1. Verify companion hash
    expected_comp_sha = str(companion_sha256 if companion_sha256 is not None else COMPANION_SHA256).strip().lower()
    comp_sha = sha256_file(pack_companion)
    if comp_sha != expected_comp_sha:
        raise ReleaseGateError(
            f"GPL 源码附件 SHA-256 不匹配: 期望 {expected_comp_sha}，实际 {comp_sha}"
        )

    # 2. Verify full ZIP CRC, forbidden files, runtime exes, inner docs/links, and byte parity
    zip_info = verify_zip_archive_and_folder_parity(pack_full_zip, ver, strict_payload=strict_payload)
    if zip_info["sha256"] != release_hashes[full_name]:
        raise ReleaseGateError(
            f"桌面测试包 ZIP 与构建发布清单 SHA-256 不一致: {zip_info['sha256']} != {release_hashes[full_name]}"
        )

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

    expected_pack_entries = {
        full_name: str(zip_info["sha256"]),
        COMPANION_NAME: expected_comp_sha,
    }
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
    for kw in (f"COZONE v{ver}", full_name, "Start-COZONE-Test.cmd", "SHA256SUMS.txt", COMPANION_NAME):
        if kw not in guide_txt:
            raise ReleaseGateError(f"测试说明.txt 缺少必要说明项: {kw}")
    check_forbidden_disclosure(guide_txt, "pack_dir:测试说明.txt")

    # Scan any remaining .md / .txt guides inside pack_dir for forbidden disclosure terms.
    for rel in sorted(pack_rel_files):
        rl = rel.lower()
        if rl.endswith((".md", ".txt")) and rl not in ("外测说明.md", "测试说明.txt"):
            doc_p = pdir / rel
            check_forbidden_disclosure(doc_p.read_text(encoding="utf-8", errors="replace"), f"pack_dir:{rel}")

    # 5. Validate optional sidecars (.sha256, SHA256SUMS-win64.txt, 测试说明-v<ver>.txt)
    sidecars_verified = _verify_pack_sidecars(
        pdir,
        ver,
        full_name,
        str(zip_info["sha256"]),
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
        "$sh = New-Object -ComObject WScript.Shell; "
        "$sc = $sh.CreateShortcut($env:CZ_LNK_OUT); "
        "$sc.TargetPath = $env:CZ_LNK_TGT; "
        "$sc.WorkingDirectory = $env:CZ_LNK_WD; "
        "$sc.Arguments = $env:CZ_LNK_ARGS; "
        "$sc.Save()"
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


def run_self_test() -> dict[str, object]:
    """Run isolated temp-dir positive & negative assertions covering every release_gate invariant."""
    ver = "1.0.5"
    full_name = expected_zip_name(ver, "full")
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
        pack_dir = root / "pack" / f"v{ver}"
        pack_dir.mkdir(parents=True)
        install_root = root / "programs"
        installed_dir = install_root / "COZONE"
        installed_dir.mkdir(parents=True)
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
            f"发行包：`{full_name}`。\n\n"
            "## 历史版本记录\n\n### v1.0.0\n\n- 跨平台。\n\n### v0.99.0\n\n- 代理。\n\n### v0.98.0\n\n- 存储。\n"
        )
        clean_ext = (
            f"# COZONE v{ver} 外测说明\n\n"
            f"包名：`{full_name}`，版本 `{ver}` / \"{ver}\"。\n"
            "五大工作台：电子书、`Ctrl+Shift+1 / 2 / 3 / 4 / 5`、`Start-COZONE-Test.cmd`、`--test-profile`。\n"
            "数据安全：`tasks.json` 只读保护、同一目录原子导出。\n"
            "四主题：`obsidian`、`midnight`、`alabaster`、`paper`。\n"
        )

        def _write_zip(dst: Path, extra: dict[str, bytes] | None = None) -> None:
            members: dict[str, bytes] = {
                "COZONE/COZONE.exe": b"MZ-SELFTEST",
                "COZONE/README.md": clean_readme.encode("utf-8"),
                "COZONE/外测说明.md": clean_ext.encode("utf-8"),
                "COZONE/Start-COZONE-Test.cmd": b"@echo off\r\n",
                "COZONE/LICENSE": b"GPL-2.0\n",
                "COZONE/THIRD_PARTY_NOTICES.md": b"# Notices\n",
                "COZONE/_internal/cozone_variant.txt": b"full\n",
                "COZONE/_internal/imageio_ffmpeg/binaries/ffmpeg-win-x86_64-v7.1.exe": b"MZ-FFMPEG",
                "COZONE/_internal/deno/deno.exe": b"MZ-DENO",
                "COZONE/_internal/PySide6/QtWebEngineProcess.exe": b"MZ-QWEP",
                "COZONE/_internal/PySide6/resources/v8_context_snapshot.bin": b"V8SNAP",
            }
            for i in range(4):
                members[f"COZONE/_internal/payload_{i}.dat"] = f"p-{i}".encode("utf-8")
            if extra:
                members.update(extra)
            with zipfile.ZipFile(dst, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                for arc, data in sorted(members.items()):
                    zf.writestr(arc, data)

        full_zip = rel_dir / full_name
        _write_zip(full_zip)
        full_sha = sha256_file(full_zip)
        (rel_dir / WIN_MANIFEST_NAME).write_text(f"{full_sha}  {full_name}\n", encoding="utf-8", newline="\n")

        shutil.copy2(full_zip, pack_dir / full_name)
        comp_path = pack_dir / COMPANION_NAME
        with zipfile.ZipFile(comp_path, "w", compression=zipfile.ZIP_DEFLATED) as czf:
            czf.writestr("NOTICE.txt", "selftest companion\n")
        comp_sha = sha256_file(comp_path)

        good_pack_sums = f"{full_sha}  {full_name}\n{comp_sha}  {COMPANION_NAME}\n"
        (pack_dir / PACK_MANIFEST_NAME).write_text(good_pack_sums, encoding="utf-8", newline="\n")
        (pack_dir / "外测说明.md").write_text(clean_ext, encoding="utf-8", newline="\n")
        (pack_dir / "测试说明.txt").write_text(
            f"COZONE v{ver}\n{full_name}\nStart-COZONE-Test.cmd\nSHA256SUMS.txt\n{COMPANION_NAME}\n",
            encoding="utf-8",
            newline="\n",
        )
        (pack_dir / f"{full_name}.sha256").write_text(f"{full_sha}  {full_name}\n", encoding="utf-8", newline="\n")
        (pack_dir / WIN_MANIFEST_NAME).write_text(f"{full_sha}  {full_name}\n", encoding="utf-8", newline="\n")
        (pack_dir / f"测试说明-v{ver}.txt").write_text(f"COZONE v{ver} 外测要点\n", encoding="utf-8", newline="\n")

        installed_exe = installed_dir / "COZONE.exe"
        installed_exe.write_bytes(b"MZ-SELFTEST")
        lnk_path = desktop_dir / "COZONE 最新版.lnk"
        _create_windows_shortcut(lnk_path, installed_exe, installed_dir)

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

        # 1. Positive full delivery verification
        pos = _verify_all()
        if not pos.get("ok"):
            raise ReleaseGateError("self-test 正向验证未返回 ok=True")
        cases.append({"name": "positive_full_delivery", "passed": True})

        # 2. Negative: bad hash in SHA256SUMS.txt
        (pack_dir / PACK_MANIFEST_NAME).write_text(
            f"{'0' * 64}  {full_name}\n{comp_sha}  {COMPANION_NAME}\n",
            encoding="utf-8",
            newline="\n",
        )
        _expect_fail("negative_bad_hash", _verify_all)
        (pack_dir / PACK_MANIFEST_NAME).write_text(good_pack_sums, encoding="utf-8", newline="\n")

        # 3. Negative: missing required file in pack_dir
        ext_backup = (pack_dir / "外测说明.md").read_text(encoding="utf-8")
        (pack_dir / "外测说明.md").unlink()
        _expect_fail("negative_missing_file", _verify_all)
        (pack_dir / "外测说明.md").write_text(ext_backup, encoding="utf-8", newline="\n")

        # 4. Negative: injected browser_bridge.json in pack_dir and inside ZIP
        bridge_pack = pack_dir / "browser_bridge.json"
        bridge_pack.write_text('{"token":"selftest"}\n', encoding="utf-8")
        _expect_fail("negative_injected_browser_bridge_json", _verify_all)
        bridge_pack.unlink()

        bad_state_zip = root / "bad_state.zip"
        _write_zip(bad_state_zip, extra={"COZONE/browser_bridge.json": b'{"token":"selftest"}'})
        _expect_fail(
            "negative_injected_browser_bridge_in_zip",
            lambda: verify_zip_archive_and_folder_parity(bad_state_zip, ver, strict_payload=True),
        )

        # 5. Negative: wrong .lnk shortcut target
        wrong_exe = root / "wrong" / "COZONE.exe"
        wrong_exe.parent.mkdir(parents=True)
        wrong_exe.write_bytes(b"MZ-WRONG")
        _create_windows_shortcut(lnk_path, wrong_exe, installed_dir)
        _expect_fail("negative_wrong_lnk", _verify_all)
        _create_windows_shortcut(lnk_path, installed_exe, installed_dir)

        # 6. Negative: forbidden disclosure word in versioned guide sidecar
        ver_guide = pack_dir / f"测试说明-v{ver}.txt"
        ver_guide.write_text(f"COZONE v{ver} 隐藏入口 说明\n", encoding="utf-8")
        _expect_fail("negative_forbidden_word", _verify_all)
        ver_guide.write_text(f"COZONE v{ver} 外测要点\n", encoding="utf-8")

        # 7. Negative: corrupted ZIP CRC payload
        corrupt_zip = root / "corrupt.zip"
        with zipfile.ZipFile(full_zip, "r") as zf_read:
            target_info = zf_read.getinfo("COZONE/README.md")
            hdr_off = target_info.header_offset
        raw_bytes = bytearray(full_zip.read_bytes())
        fname_len = int.from_bytes(raw_bytes[hdr_off + 26 : hdr_off + 28], "little")
        extra_len = int.from_bytes(raw_bytes[hdr_off + 28 : hdr_off + 30], "little")
        payload_off = hdr_off + 30 + fname_len + extra_len
        raw_bytes[payload_off] ^= 0xFF
        corrupt_zip.write_bytes(bytes(raw_bytes))
        _expect_fail(
            "negative_corrupt_zip_crc",
            lambda: verify_zip_archive_and_folder_parity(corrupt_zip, ver, strict_payload=True),
        )

    return {
        "ok": True,
        "passed": len(cases),
        "total": len(cases),
        "cases": cases,
    }


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="COZONE release manifest, doc link, and delivery verifier")
    sub = p.add_subparsers(dest="cmd", required=True)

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
    p_man.add_argument("--variant", action="append", dest="variants", required=True)
    p_man.add_argument("--tag", default="")
    p_man.add_argument("--strict-payload", action="store_true", default=False)

    p_vman = sub.add_parser("verify-manifest", help="Verify existing release/SHA256SUMS-win64.txt via app_updater")
    p_vman.add_argument("--root", required=True, type=Path)
    p_vman.add_argument("--version", required=True)
    p_vman.add_argument("--variant", action="append", dest="variants", default=None)

    p_del = sub.add_parser("verify-delivery", help="Verify delivered desktop package, manifest, and shortcut")
    p_del.add_argument("--version", required=True)
    p_del.add_argument("--source-root", required=True, type=Path)
    p_del.add_argument("--pack-dir", required=True, type=Path)
    p_del.add_argument("--install-root", type=Path, default=None)
    p_del.add_argument("--desktop-dir", type=Path, default=None)
    p_del.add_argument("--no-install", action="store_true")
    p_del.add_argument("--variant", action="append", dest="variants", default=None)
    p_del.add_argument("--strict-payload", action="store_true", default=False)
    p_del.add_argument("--report", type=Path, default=None, help="Write full JSON audit report to disk")

    p_st = sub.add_parser("self-test", help="Run isolated positive and negative release gate self-tests")
    p_st.add_argument("--report", type=Path, default=None, help="Write self-test JSON report to disk")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    report_path: Path | None = getattr(args, "report", None)
    try:
        if args.cmd == "prepare-docs":
            if args.bundle is None:
                res = verify_repo_docs(args.repo, args.version)
            else:
                res = prepare_bundle_docs(args.repo, args.bundle, args.version)
        elif args.cmd == "manifest":
            res = write_release_manifest(
                args.root,
                args.version,
                args.variants,
                tag=args.tag,
                strict_payload=True if args.strict_payload else None,
            )
        elif args.cmd == "verify-manifest":
            variants = args.variants or ["full"]
            rel_dir = args.root.resolve() / "release"
            hashes = verify_manifest_with_app_updater(
                rel_dir / WIN_MANIFEST_NAME,
                release_dir=rel_dir,
                version=args.version,
                variants=variants,
            )
            res = {"version": validate_version_str(args.version), "hashes": hashes}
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
            )
        elif args.cmd == "self-test":
            res = run_self_test()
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
