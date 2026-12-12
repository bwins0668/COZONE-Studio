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
import zipfile
import zlib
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

    ext_txt = (bundle / "外测说明.md").read_text(encoding="utf-8")
    verify_external_test_doc_content(ext_txt, ver)

    broken = find_broken_markdown_links(bundle)
    if broken:
        sample = ", ".join(f"{m} -> {t}" for m, t in broken[:8])
        raise ReleaseGateError(f"包内 Markdown 存在失效本地相对链接 ({len(broken)} 处): {sample}")

    if repo_root is not None:
        repo = repo_root.resolve()
        repo_readme = repo / "README.md"
        if repo_readme.is_file():
            verify_readme_content(repo_readme.read_text(encoding="utf-8"), ver, check_history_preserved=True)
            repo_broken = find_broken_markdown_links(repo, [repo_readme, resolve_external_test_doc(repo, ver)])
            if repo_broken:
                sample = ", ".join(f"{m} -> {t}" for m, t in repo_broken[:8])
                raise ReleaseGateError(f"仓库 README/外测说明 存在失效本地相对链接: {sample}")


def verify_zip_archive_and_folder_parity(
    zip_path: Path,
    version: str,
    *,
    dist_folder: Path | None = None,
) -> dict[str, object]:
    """Run CRC check, structure/doc validation, and optional byte parity check against ``dist_folder``."""
    ver = validate_version_str(version)
    if not zip_path.is_file():
        raise ReleaseGateError(f"ZIP 产物不存在: {zip_path}")

    try:
        zf_ctx = zipfile.ZipFile(zip_path, "r")
    except (zipfile.BadZipFile, OSError) as exc:
        raise ReleaseGateError(f"ZIP 无法打开或头部损坏 ({exc}): {zip_path}") from exc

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

        readme_txt = zf.read("COZONE/README.md").decode("utf-8")
        verify_readme_content(readme_txt, ver, check_history_preserved=True)
        ext_txt = zf.read("COZONE/外测说明.md").decode("utf-8")
        verify_external_test_doc_content(ext_txt, ver)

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


def verify_delivery_package(
    *,
    version: str,
    source_root: Path,
    pack_dir: Path,
    install_root: Path | None = None,
    desktop_dir: Path | None = None,
    no_install: bool = False,
    variants: Sequence[str] = ("full",),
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
    comp_sha = sha256_file(pack_companion)
    if comp_sha != COMPANION_SHA256:
        raise ReleaseGateError(
            f"GPL 源码附件 SHA-256 不匹配: 期望 {COMPANION_SHA256}，实际 {comp_sha}"
        )

    # 2. Verify full ZIP CRC, inner docs/links, and byte parity with release manifest
    zip_info = verify_zip_archive_and_folder_parity(pack_full_zip, ver)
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
        COMPANION_NAME: COMPANION_SHA256,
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

    # 4. Verify standalone external test docs in packDir (content + zero dangling relative links)
    ext_txt = pack_ext_md.read_text(encoding="utf-8")
    verify_external_test_doc_content(ext_txt, ver)
    broken_pack_links = find_broken_markdown_links(pdir, [pack_ext_md])
    if broken_pack_links:
        raise ReleaseGateError(f"桌面便携测试包 外测说明.md 含有悬空本地链接: {broken_pack_links}")

    guide_txt = pack_guide_txt.read_text(encoding="utf-8")
    for kw in (f"COZONE v{ver}", full_name, "Start-COZONE-Test.cmd", "SHA256SUMS.txt", COMPANION_NAME):
        if kw not in guide_txt:
            raise ReleaseGateError(f"测试说明.txt 缺少必要说明项: {kw}")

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
        "version": ver,
        "pack_dir": str(pdir),
        "full_zip_sha256": zip_info["sha256"],
        "shortcut": shortcut_info,
    }


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="COZONE release manifest, doc link, and delivery verifier")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_docs = sub.add_parser("prepare-docs", help="Copy & validate release documentation in a built bundle folder")
    p_docs.add_argument("--repo", required=True, type=Path)
    p_docs.add_argument("--bundle", required=True, type=Path)
    p_docs.add_argument("--version", required=True)

    p_man = sub.add_parser("manifest", help="Generate and verify release/SHA256SUMS-win64.txt")
    p_man.add_argument("--root", required=True, type=Path)
    p_man.add_argument("--version", required=True)
    p_man.add_argument("--variant", action="append", dest="variants", required=True)
    p_man.add_argument("--tag", default="")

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
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        if args.cmd == "prepare-docs":
            res = prepare_bundle_docs(args.repo, args.bundle, args.version)
        elif args.cmd == "manifest":
            res = write_release_manifest(args.root, args.version, args.variants, tag=args.tag)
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
            )
        else:
            raise ReleaseGateError(f"未知子命令: {args.cmd}")
    except ReleaseGateError as exc:
        print(f"RELEASE_GATE_ERROR: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(res, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
