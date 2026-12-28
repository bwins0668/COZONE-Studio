"""TDD regression suite for S24: user_data_guard, ZIP-free Setup EXE release_gate, and external test docs."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

import cozone
from cozone.core import app_updater
from tools import release_gate

REPO_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable


def _make_clean_setup_readme(
    version: str = "1.0.9",
    extra_current: str = "",
    extra_history: str = "",
) -> str:
    setup_name = release_gate.expected_windows_name(version, "full")
    return (
        f"# COZONE v{version}（Windows / macOS）\n\n"
        f"当前版本：**v{version}**。\n\n"
        "内置 `obsidian`、`midnight`、`alabaster`、`paper` 四套深浅主题。\n\n"
        "### 五大主工作台\n"
        "- **影院**（`Ctrl+Shift+1`）\n"
        "- **直播**（`Ctrl+Shift+2`）\n"
        "- **音乐**（`Ctrl+Shift+3`）\n"
        "- **采集**（`Ctrl+Shift+4`）\n"
        "- **电子书**（`Ctrl+Shift+5`）\n\n"
        "快捷键：`Ctrl+Shift+1 / 2 / 3 / 4 / 5`，隔离启动：`Start-COZONE-Test.cmd` / `--test-profile`。\n"
        f"安装程序：`{setup_name}`。\n"
        f"{extra_current}\n"
        "---\n\n"
        "## 历史版本记录\n\n"
        f"### v{version}\n\n"
        f"- 持久化与质量加固。{extra_history}\n\n"
        "### v1.0.0\n\n- 跨平台支持。\n\n"
        "### v0.99.0\n\n- 视觉与代理优化。\n\n"
        "### v0.98.0\n\n- 断流与存储优化。\n"
    )


def _make_clean_setup_ext_doc(version: str = "1.0.9", extra: str = "") -> str:
    setup_name = release_gate.expected_windows_name(version, "full")
    return (
        f"# COZONE v{version} 外测使用说明\n\n"
        f"1. 运行 `{setup_name}` 完成当前用户安装，双击 `Start-COZONE-Test.cmd` 或执行 `COZONE.exe --test-profile`，"
        f'确认当前版本为 `{version}`（自检输出 "{version}"）。\n'
        "2. 按 `Ctrl+Shift+1 / 2 / 3 / 4 / 5` 切换五大工作台，在电子书工作台选择源文件同一目录执行原子导出。\n"
        "3. 锁定 `tasks.json` 时自动进入只读保护模式。\n"
        "4. 切换 `obsidian`、`midnight`、`alabaster`、`paper` 四套主题并检查高分屏缩放。\n"
        f"{extra}\n"
    )


def _build_synthetic_full_release(
    root: Path,
    *,
    version: str | None = None,
    include_runtime_exes: bool = True,
    ffmpeg_name: str = "imageio_ffmpeg/binaries/ffmpeg-win-x86_64-v7.1.exe",
    include_v8_bin: bool = True,
    extra_dist_files: dict[str, bytes] | None = None,
    readme_text: str | None = None,
    ext_doc_text: str | None = None,
    with_shortcut: bool = True,
    write_manifest: bool = True,
    installer_bytes: bytes | None = None,
) -> dict[str, object]:
    """Construct an isolated synthetic Windows Setup EXE release + ZIP-free pack_dir + install/shortcut."""
    ver = version or cozone.__version__
    source_root = root / "source"
    release_dir = source_root / "release"
    release_dir.mkdir(parents=True, exist_ok=True)
    dist_dir = source_root / "dist-full" / "COZONE"
    dist_dir.mkdir(parents=True, exist_ok=True)
    pack_dir = root / "pack" / f"v{ver}"
    pack_dir.mkdir(parents=True, exist_ok=True)
    install_root = root / "programs"
    installed_dir = install_root / "COZONE"
    desktop_dir = root / "desktop"
    desktop_dir.mkdir(parents=True, exist_ok=True)

    setup_name = release_gate.expected_windows_name(ver, "full")
    setup_exe = release_dir / setup_name

    readme = readme_text if readme_text is not None else _make_clean_setup_readme(ver)
    ext_doc = ext_doc_text if ext_doc_text is not None else _make_clean_setup_ext_doc(ver)

    entries: dict[str, bytes] = {
        "COZONE.exe": release_gate._make_minimal_pe_bytes(b"SYNTHETIC-COZONE-APP"),
        "README.md": readme.encode("utf-8"),
        "外测说明.md": ext_doc.encode("utf-8"),
        "Start-COZONE-Test.cmd": b"@echo off\r\nCOZONE.exe --test-profile\r\n",
        "LICENSE": b"GPL-2.0\n",
        "THIRD_PARTY_NOTICES.md": b"# Third Party Notices\n",
        "_internal/cozone_variant.txt": b"full\n",
    }
    for idx in range(8):
        entries[f"_internal/mod_{idx:02d}.dat"] = f"mod-{idx}".encode("utf-8")

    if include_runtime_exes:
        entries[f"_internal/{ffmpeg_name}"] = app_updater.make_minimal_pe_bytes(b"FFMPEG")
        entries["_internal/deno/deno.exe"] = app_updater.make_minimal_pe_bytes(b"DENO")
        entries["_internal/PySide6/QtWebEngineProcess.exe"] = app_updater.make_minimal_pe_bytes(b"QWEP")
    if include_v8_bin:
        entries["_internal/PySide6/resources/v8_context_snapshot.bin"] = b"V8SNAP"
    if extra_dist_files:
        entries.update(extra_dist_files)

    for rel, data in sorted(entries.items()):
        dst = dist_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(data)

    payload_bytes = (
        installer_bytes
        if installer_bytes is not None
        else app_updater.make_minimal_pe_bytes(f"SYNTHETIC-INNO-SETUP-v{ver}".encode("ascii"))
    )
    setup_exe.write_bytes(payload_bytes)
    setup_sha = release_gate.sha256_file(setup_exe)

    if write_manifest:
        release_gate.write_release_manifest(source_root, ver, ["full"])
    else:
        (release_dir / release_gate.WIN_MANIFEST_NAME).write_text(
            f"{setup_sha}  {setup_name}\n", encoding="utf-8", newline="\n"
        )

    shutil.copy2(setup_exe, pack_dir / setup_name)
    (pack_dir / release_gate.PACK_MANIFEST_NAME).write_text(
        f"{setup_sha}  {setup_name}\n",
        encoding="utf-8",
        newline="\n",
    )
    (pack_dir / "外测说明.md").write_text(ext_doc, encoding="utf-8", newline="\n")
    (pack_dir / "测试说明.txt").write_text(
        f"COZONE v{ver} 向导安装说明\n"
        f"安装包：{setup_name}\n"
        f"隔离启动：Start-COZONE-Test.cmd\n"
        f"校验清单：SHA256SUMS.txt\n",
        encoding="utf-8",
        newline="\n",
    )

    shutil.copytree(dist_dir, installed_dir)
    licenses_dir = installed_dir / "licenses"
    licenses_dir.mkdir(parents=True, exist_ok=True)
    companion_path = licenses_dir / release_gate.COMPANION_NAME
    with zipfile.ZipFile(companion_path, "w", compression=zipfile.ZIP_DEFLATED) as czf:
        czf.writestr("README.txt", "synthetic gpl source companion\n")
    comp_sha = release_gate.sha256_file(companion_path)

    installed_exe = installed_dir / "COZONE.exe"
    lnk_path = desktop_dir / "COZONE 最新版.lnk"
    if with_shortcut:
        release_gate._create_windows_shortcut(lnk_path, installed_exe, installed_dir)

    receipt = {
        "version": ver,
        "installer": setup_name,
        "sha256": setup_sha,
        "size": len(payload_bytes),
        "installed_exe": str(installed_exe),
        "shortcut": str(lnk_path),
        "files": [setup_name, release_gate.PACK_MANIFEST_NAME, "外测说明.md", "测试说明.txt"],
    }
    (pack_dir / release_gate.DELIVERY_RECEIPT_NAME).write_text(
        json.dumps(receipt, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )

    return {
        "version": ver,
        "source_root": source_root,
        "release_dir": release_dir,
        "dist_dir": dist_dir,
        "setup_name": setup_name,
        "setup_exe": setup_exe,
        "pack_dir": pack_dir,
        "install_root": install_root,
        "installed_dir": installed_dir,
        "installed_exe": installed_exe,
        "desktop_dir": desktop_dir,
        "lnk_path": lnk_path,
        "companion_sha256": comp_sha,
        "setup_sha256": setup_sha,
    }


# =====================================================================
# 1. tools/user_data_guard.py tests
# =====================================================================


def test_user_data_guard_snapshot_schema_and_verify_untouched(tmp_path: Path) -> None:
    from tools import user_data_guard

    root_a = tmp_path / "roaming_cozone"
    (root_a / "cache" / "covers").mkdir(parents=True)
    f1 = root_a / "settings.json"
    f1.write_bytes(b'{"theme":"obsidian"}\n')
    f2 = root_a / "cache" / "covers" / "item.img"
    f2.write_bytes(b"\x89PNG\r\n\x1a\n" + os.urandom(512))

    root_empty = tmp_path / "empty_root"
    root_empty.mkdir()
    root_missing = tmp_path / "does_not_exist"

    baseline_path = tmp_path / "baseline.json"
    audit_path = tmp_path / "audit.json"

    rc_snap = user_data_guard.main(
        [
            "snapshot",
            "--out",
            str(baseline_path),
            "--roots",
            f"appdata_cozone={root_a}",
            f"localappdata_cozone={root_empty}",
            f"localappdata_omnigrab={root_missing}",
        ]
    )
    assert rc_snap == 0
    assert baseline_path.is_file()

    baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
    assert baseline["schema"] == 1
    assert isinstance(baseline["captured_at"], str) and baseline["captured_at"]
    assert baseline["total_files"] == 2
    assert set(baseline["roots"].keys()) == {"appdata_cozone", "localappdata_cozone", "localappdata_omnigrab"}
    assert baseline["roots"]["appdata_cozone"]["exists"] is True
    assert baseline["roots"]["appdata_cozone"]["files"] == 2
    assert baseline["roots"]["appdata_cozone"]["bytes"] == f1.stat().st_size + f2.stat().st_size
    assert baseline["roots"]["localappdata_cozone"]["exists"] is True
    assert baseline["roots"]["localappdata_cozone"]["files"] == 0
    assert baseline["roots"]["localappdata_omnigrab"]["exists"] is False
    assert baseline["roots"]["localappdata_omnigrab"]["files"] == 0

    by_rel = {item["rel_path"]: item for item in baseline["files"]}
    assert set(by_rel.keys()) == {"settings.json", "cache/covers/item.img"}
    for item in baseline["files"]:
        assert set(item.keys()) == {"root", "root_dir", "rel_path", "size", "mtime_ns", "sha256"}
        assert item["root"] == "appdata_cozone"
    assert by_rel["settings.json"]["sha256"] == hashlib.sha256(f1.read_bytes()).hexdigest()
    assert by_rel["cache/covers/item.img"]["sha256"] == hashlib.sha256(f2.read_bytes()).hexdigest()

    rc_ver = user_data_guard.main(["verify", "--baseline", str(baseline_path), "--report", str(audit_path)])
    assert rc_ver == 0
    audit = json.loads(audit_path.read_text(encoding="utf-8"))
    assert audit["untouched"] is True
    assert audit["checked_files"] == 2
    assert audit["deleted"] == []
    assert audit["modified"] == []
    assert audit["errors"] == []


def test_user_data_guard_detects_deletion_truncation_and_sha_drift(tmp_path: Path) -> None:
    from tools import user_data_guard

    root_a = tmp_path / "user_root"
    root_a.mkdir()
    f_del = root_a / "will_delete.db"
    f_trunc = root_a / "will_truncate.json"
    f_flip = root_a / "same_size_drift.bin"
    f_keep = root_a / "untouched.txt"

    f_del.write_bytes(b"sqlite-bytes-123456")
    f_trunc.write_bytes(b"original-content-abcdef")
    f_flip.write_bytes(b"AAAA1111BBBB2222")
    f_keep.write_bytes(b"keep-me-intact")

    baseline_path = tmp_path / "baseline.json"
    audit_path = tmp_path / "audit.json"
    assert user_data_guard.main(["snapshot", "--out", str(baseline_path), "--roots", f"data={root_a}"]) == 0

    # Mutate after snapshot
    f_del.unlink()
    f_trunc.write_bytes(b"")  # 0-byte truncation
    f_flip.write_bytes(b"AAAA1111BBBB2223")  # exact same size, 1-byte SHA drift

    rc = user_data_guard.main(["verify", "--baseline", str(baseline_path), "--report", str(audit_path)])
    assert rc != 0
    audit = json.loads(audit_path.read_text(encoding="utf-8"))
    assert audit["untouched"] is False
    assert audit["checked_files"] == 4
    assert [d["rel_path"] for d in audit["deleted"]] == ["will_delete.db"]
    mod_rels = {m["rel_path"] for m in audit["modified"]}
    assert mod_rels == {"will_truncate.json", "same_size_drift.bin"}


def test_user_data_guard_handles_removed_root_directory_cleanly(tmp_path: Path) -> None:
    from tools import user_data_guard

    root_a = tmp_path / "vanishing_root"
    root_a.mkdir()
    (root_a / "vault.bin").write_bytes(b"\x01\x02\x03\x04")

    baseline_path = tmp_path / "baseline.json"
    audit_path = tmp_path / "audit.json"
    assert user_data_guard.main(["snapshot", "--out", str(baseline_path), "--roots", f"appdata_cozone={root_a}"]) == 0

    shutil.rmtree(root_a)

    rc = user_data_guard.main(["verify", "--baseline", str(baseline_path), "--report", str(audit_path)])
    assert rc != 0
    audit = json.loads(audit_path.read_text(encoding="utf-8"))
    assert audit["untouched"] is False
    assert audit["checked_files"] == 1
    assert len(audit["deleted"]) == 1
    assert audit["deleted"][0]["rel_path"] == "vault.bin"


def test_user_data_guard_default_roots_and_zero_plaintext_logging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from tools import user_data_guard

    roaming = tmp_path / "AppData" / "Roaming"
    local = tmp_path / "AppData" / "Local"
    (roaming / "COZONE").mkdir(parents=True)
    (local / "COZONE").mkdir(parents=True)
    (roaming / "OmniGrab").mkdir(parents=True)
    # Intentionally omit local/OmniGrab to test missing default root handling

    sentinel = "SUPER_SECRET_BEARER_TOKEN_NEVER_LOG_773311"
    secret_file = roaming / "COZONE" / "browser_bridge.json"
    secret_file.write_text(json.dumps({"token": sentinel}), encoding="utf-8")
    before_mtime = secret_file.stat().st_mtime_ns

    monkeypatch.setenv("APPDATA", str(roaming))
    monkeypatch.setenv("LOCALAPPDATA", str(local))

    baseline_path = tmp_path / "default_baseline.json"
    audit_path = tmp_path / "default_audit.json"

    assert user_data_guard.main(["snapshot", "--out", str(baseline_path)]) == 0
    snap_out = capsys.readouterr()
    assert sentinel not in snap_out.out
    assert sentinel not in snap_out.err
    assert sentinel not in baseline_path.read_text(encoding="utf-8")

    assert user_data_guard.main(["verify", "--baseline", str(baseline_path), "--report", str(audit_path)]) == 0
    ver_out = capsys.readouterr()
    assert sentinel not in ver_out.out
    assert sentinel not in ver_out.err
    assert sentinel not in audit_path.read_text(encoding="utf-8")
    assert secret_file.stat().st_mtime_ns == before_mtime


# =====================================================================
# 2. tools/release_gate.py ZIP-free Setup EXE gate tests
# =====================================================================


def test_prepare_docs_optional_bundle_and_default_repo(tmp_path: Path) -> None:
    ver = cozone.__version__
    assert ver == "1.10.0"
    # Verify CLI defaults: --repo defaults to REPO_ROOT and --bundle is optional
    parsed = release_gate._build_parser().parse_args(["prepare-docs", "--version", ver])
    assert parsed.repo == release_gate.REPO_ROOT
    assert parsed.bundle is None

    fake_repo = tmp_path / "repo"
    (fake_repo / "docs").mkdir(parents=True)
    (fake_repo / "README.md").write_text(_make_clean_setup_readme(ver), encoding="utf-8")
    shutil.copy2(REPO_ROOT / "docs" / "v1100-external-test.md", fake_repo / "docs" / "v1100-external-test.md")

    rc = release_gate.main(["prepare-docs", "--repo", str(fake_repo), "--version", ver])
    assert rc == 0

    # Broken link in README.md MUST fail repo-only prepare-docs
    (fake_repo / "README.md").write_text(
        _make_clean_setup_readme(ver, extra_current="参考 [缺失文档](docs/does-not-exist.md)。"),
        encoding="utf-8",
    )
    assert release_gate.main(["prepare-docs", "--repo", str(fake_repo), "--version", ver]) != 0

    # Retired Windows ZIP name in README.md MUST fail repo-only prepare-docs
    (fake_repo / "README.md").write_text(
        _make_clean_setup_readme(ver, extra_current=f"旧包：COZONE-win64-v{ver}.zip。"),
        encoding="utf-8",
    )
    assert release_gate.main(["prepare-docs", "--repo", str(fake_repo), "--version", ver]) != 0

    # Forbidden disclosure in README.md current section MUST fail repo-only prepare-docs
    (fake_repo / "README.md").write_text(
        _make_clean_setup_readme(ver, extra_current="测试 隐藏入口 说明。"),
        encoding="utf-8",
    )
    assert release_gate.main(["prepare-docs", "--repo", str(fake_repo), "--version", ver]) != 0

    # Clean README + retired Windows ZIP in external test doc MUST fail
    (fake_repo / "README.md").write_text(_make_clean_setup_readme(ver), encoding="utf-8")
    (fake_repo / "docs" / "v1100-external-test.md").write_text(
        _make_clean_setup_ext_doc(ver, extra=f"请解压 COZONE-win64-v{ver}.zip。"),
        encoding="utf-8",
    )
    assert release_gate.main(["prepare-docs", "--repo", str(fake_repo), "--version", ver]) != 0

    # Clean README + forbidden word in external test doc MUST fail
    (fake_repo / "docs" / "v1100-external-test.md").write_text(
        _make_clean_setup_ext_doc(ver, extra="不要提 五击 进入。"),
        encoding="utf-8",
    )
    assert release_gate.main(["prepare-docs", "--repo", str(fake_repo), "--version", ver]) != 0


@pytest.mark.parametrize(
    "bad_filename",
    [
        "cinema_state.db",
        "cache/history.sqlite3",
        "dpapi_secret.bin",
        "cookies.txt",
        "cookies_export.json",
        "password_vault.json",
        "browser_bridge.json",
        "db_p5_state.json",
        "db_cache_state.json",
        "search_history.json",
        "tasks.json",
        "tasks_readonly_delta.json",
        "music_last_session.json",
        "library_playback.json",
    ],
)
def test_rejects_forbidden_state_files_in_payload_and_pack_dir(tmp_path: Path, bad_filename: str) -> None:
    ver = cozone.__version__
    # 1. Forbidden file inside installer payload tree MUST be unconditionally rejected
    env_payload = _build_synthetic_full_release(
        tmp_path / "case_payload",
        version=ver,
        extra_dist_files={bad_filename: b"secret-state"},
        with_shortcut=False,
        write_manifest=False,
    )
    with pytest.raises(release_gate.ReleaseGateError, match="禁止|状态|机密"):
        release_gate._installer_payload(env_payload["dist_dir"], ver)  # type: ignore[arg-type]
    with pytest.raises(release_gate.ReleaseGateError, match="禁止|状态|机密"):
        release_gate.write_release_manifest(env_payload["source_root"], ver, ["full"])  # type: ignore[arg-type]

    # 2. Forbidden file inside desktop delivery pack_dir MUST be unconditionally rejected
    env_pack = _build_synthetic_full_release(tmp_path / "case_pack", version=ver, with_shortcut=False)
    injected = Path(env_pack["pack_dir"]) / bad_filename  # type: ignore[arg-type]
    injected.parent.mkdir(parents=True, exist_ok=True)
    injected.write_bytes(b"secret-state")
    with pytest.raises(release_gate.ReleaseGateError, match="禁止|状态|机密"):
        release_gate.verify_delivery_package(
            version=ver,
            source_root=env_pack["source_root"],  # type: ignore[arg-type]
            pack_dir=env_pack["pack_dir"],  # type: ignore[arg-type]
            no_install=True,
            companion_sha256=str(env_pack["companion_sha256"]),
        )


def test_strict_payload_runtime_executables_and_v8_snapshot_allowlist(tmp_path: Path) -> None:
    ver = cozone.__version__
    # 1. Valid real-style full Setup EXE payload (with ffmpeg-win-x86_64-v7.1.exe + v8_context_snapshot.bin) PASSES
    ok_env = _build_synthetic_full_release(tmp_path / "ok_real", version=ver, with_shortcut=False)
    res = release_gate.verify_delivery_package(
        version=ver,
        source_root=ok_env["source_root"],  # type: ignore[arg-type]
        pack_dir=ok_env["pack_dir"],  # type: ignore[arg-type]
        no_install=True,
        strict_payload=True,
        companion_sha256=str(ok_env["companion_sha256"]),
    )
    assert res["ok"] is True
    assert res["strict_payload_checked"] is True
    assert set(res["runtime_executables"].keys()) == {"COZONE.exe", "ffmpeg.exe", "deno.exe", "QtWebEngineProcess.exe"}  # type: ignore[union-attr]

    # 2. Also accepts plain ffmpeg.exe basename
    ok_plain = _build_synthetic_full_release(
        tmp_path / "ok_plain", version=ver, ffmpeg_name="ffmpeg.exe", with_shortcut=False
    )
    res2 = release_gate.verify_delivery_package(
        version=ver,
        source_root=ok_plain["source_root"],  # type: ignore[arg-type]
        pack_dir=ok_plain["pack_dir"],  # type: ignore[arg-type]
        no_install=True,
        strict_payload=True,
        companion_sha256=str(ok_plain["companion_sha256"]),
    )
    assert res2["ok"] is True
    assert res2["strict_payload_checked"] is True

    # 3. Missing runtime executables -> rejected by installer payload & manifest gate
    missing_env = _build_synthetic_full_release(
        tmp_path / "missing_exes",
        version=ver,
        include_runtime_exes=False,
        with_shortcut=False,
        write_manifest=False,
    )
    with pytest.raises(release_gate.ReleaseGateError, match="运行时可执行文件"):
        release_gate._installer_payload(missing_env["dist_dir"], ver)  # type: ignore[arg-type]
    with pytest.raises(release_gate.ReleaseGateError, match="运行时可执行文件"):
        release_gate.write_release_manifest(missing_env["source_root"], ver, ["full"])  # type: ignore[arg-type]


def test_rejects_non_pe_installer_stray_windows_zip_and_bad_receipt(tmp_path: Path) -> None:
    ver = cozone.__version__
    env = _build_synthetic_full_release(tmp_path / "zipfree_checks", version=ver, with_shortcut=True)
    rel_dir = Path(env["release_dir"])  # type: ignore[arg-type]
    pack_dir = Path(env["pack_dir"])  # type: ignore[arg-type]
    setup_name = str(env["setup_name"])

    # Positive: pre-1.0.9 historical archive in release/ stays allowed and untouched
    hist_zip = rel_dir / "COZONE-win64-v1.0.3.zip"
    hist_zip.write_bytes(b"historical-pre-109")
    res_pos = release_gate.verify_delivery_package(
        version=ver,
        source_root=env["source_root"],  # type: ignore[arg-type]
        pack_dir=pack_dir,
        install_root=env["install_root"],  # type: ignore[arg-type]
        desktop_dir=env["desktop_dir"],  # type: ignore[arg-type]
        companion_sha256=str(env["companion_sha256"]),
    )
    assert res_pos["ok"] is True
    assert hist_zip.read_bytes() == b"historical-pre-109"

    # Negative 1: non-PE fake .exe (even with matching SHA-256) MUST be rejected
    fake_rel = tmp_path / "non_pe_rel"
    fake_rel.mkdir(parents=True)
    fake_exe = fake_rel / setup_name
    fake_exe.write_bytes(b"PK\x03\x04THIS-IS-NOT-A-PE-BINARY" + b"\x00" * 64)
    fake_sha = release_gate.sha256_file(fake_exe)
    fake_man = fake_rel / release_gate.WIN_MANIFEST_NAME
    fake_man.write_text(f"{fake_sha}  {setup_name}\n", encoding="utf-8", newline="\n")
    with pytest.raises(release_gate.ReleaseGateError, match="PE"):
        release_gate.verify_pe_installer(fake_exe)
    with pytest.raises(release_gate.ReleaseGateError, match="PE"):
        release_gate.verify_manifest_with_app_updater(fake_man, release_dir=fake_rel, version=ver, variants=["full"])

    # Negative 2: stray v1.0.9 Windows .zip in release/ MUST be rejected
    stray_rel_zip = rel_dir / f"COZONE-win64-v{ver}.zip"
    stray_rel_zip.write_bytes(b"PK\x03\x04stray")
    with pytest.raises(release_gate.ReleaseGateError, match="ZIP"):
        release_gate.verify_delivery_package(
            version=ver,
            source_root=env["source_root"],  # type: ignore[arg-type]
            pack_dir=pack_dir,
            no_install=True,
            companion_sha256=str(env["companion_sha256"]),
        )
    stray_rel_zip.unlink()

    # Negative 3: ANY .zip in desktop pack_dir MUST be rejected
    stray_pack_zip = pack_dir / f"COZONE-win64-v{ver}.zip"
    stray_pack_zip.write_bytes(b"PK\x03\x04stray")
    with pytest.raises(release_gate.ReleaseGateError, match="ZIP"):
        release_gate.verify_delivery_package(
            version=ver,
            source_root=env["source_root"],  # type: ignore[arg-type]
            pack_dir=pack_dir,
            no_install=True,
            companion_sha256=str(env["companion_sha256"]),
        )
    stray_pack_zip.unlink()

    # Negative 4: lite variant on v1.0.9+ MUST be rejected
    with pytest.raises(release_gate.ReleaseGateError, match="full|完整版"):
        release_gate.write_release_manifest(env["source_root"], ver, ["full", "lite"])  # type: ignore[arg-type]

    # Negative 5: delivery receipt listing a retired .zip MUST be rejected
    receipt_path = pack_dir / release_gate.DELIVERY_RECEIPT_NAME
    orig_receipt = receipt_path.read_text(encoding="utf-8")
    bad_receipt = json.loads(orig_receipt)
    bad_receipt["files"] = [setup_name, f"COZONE-win64-v{ver}.zip"]
    receipt_path.write_text(json.dumps(bad_receipt, ensure_ascii=False), encoding="utf-8", newline="\n")
    with pytest.raises(release_gate.ReleaseGateError, match="ZIP"):
        release_gate.verify_delivery_package(
            version=ver,
            source_root=env["source_root"],  # type: ignore[arg-type]
            pack_dir=pack_dir,
            no_install=True,
            companion_sha256=str(env["companion_sha256"]),
        )
    receipt_path.write_text(orig_receipt, encoding="utf-8", newline="\n")

    # Negative 6: installed file drift vs installer-build.json MUST be rejected
    installed_exe = Path(env["installed_exe"])  # type: ignore[arg-type]
    orig_installed = installed_exe.read_bytes()
    installed_exe.write_bytes(orig_installed + b"DRIFT")
    with pytest.raises(release_gate.ReleaseGateError, match="摘要不匹配|缺失"):
        release_gate.verify_delivery_package(
            version=ver,
            source_root=env["source_root"],  # type: ignore[arg-type]
            pack_dir=pack_dir,
            install_root=env["install_root"],  # type: ignore[arg-type]
            desktop_dir=env["desktop_dir"],  # type: ignore[arg-type]
            companion_sha256=str(env["companion_sha256"]),
        )
    installed_exe.write_bytes(orig_installed)


@pytest.mark.parametrize("word", ["JavDB", "五击", "五次", "连点", "隐藏入口", "隐藏工作区"])
def test_forbidden_disclosure_scan_in_payload_and_pack_dir(tmp_path: Path, word: str) -> None:
    ver = cozone.__version__
    # 1. Inside dist-full/COZONE/外测说明.md
    env1 = _build_synthetic_full_release(
        tmp_path / f"payload_{word}",
        version=ver,
        ext_doc_text=_make_clean_setup_ext_doc(ver, extra=f"此处误写 {word} 词条。"),
        with_shortcut=False,
        write_manifest=False,
    )
    with pytest.raises(release_gate.ReleaseGateError, match="禁止披露"):
        release_gate._installer_payload(env1["dist_dir"], ver)  # type: ignore[arg-type]

    # 2. Inside pack_dir 测试说明.txt
    env2 = _build_synthetic_full_release(tmp_path / f"pack_{word}", version=ver, with_shortcut=False)
    guide = Path(env2["pack_dir"]) / "测试说明.txt"  # type: ignore[arg-type]
    guide.write_text(guide.read_text(encoding="utf-8") + f"\n泄露：{word}\n", encoding="utf-8")
    with pytest.raises(release_gate.ReleaseGateError, match="禁止披露"):
        release_gate.verify_delivery_package(
            version=ver,
            source_root=env2["source_root"],  # type: ignore[arg-type]
            pack_dir=env2["pack_dir"],  # type: ignore[arg-type]
            no_install=True,
            companion_sha256=str(env2["companion_sha256"]),
        )

    # 3. Inside pack_dir 交付回执.json
    env3 = _build_synthetic_full_release(tmp_path / f"receipt_{word}", version=ver, with_shortcut=False)
    receipt_p = Path(env3["pack_dir"]) / release_gate.DELIVERY_RECEIPT_NAME  # type: ignore[arg-type]
    rec = json.loads(receipt_p.read_text(encoding="utf-8"))
    rec["note"] = f"泄露：{word}"
    receipt_p.write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8", newline="\n")
    with pytest.raises(release_gate.ReleaseGateError, match="禁止披露"):
        release_gate.verify_delivery_package(
            version=ver,
            source_root=env3["source_root"],  # type: ignore[arg-type]
            pack_dir=env3["pack_dir"],  # type: ignore[arg-type]
            no_install=True,
            companion_sha256=str(env3["companion_sha256"]),
        )


def test_sidecar_sha256_manifest_and_versioned_guide_checks(tmp_path: Path) -> None:
    ver = cozone.__version__
    env = _build_synthetic_full_release(tmp_path / "sidecars", version=ver, with_shortcut=True)
    pdir = Path(env["pack_dir"])  # type: ignore[arg-type]
    setup_name = str(env["setup_name"])
    setup_sha = str(env["setup_sha256"])

    # Valid sidecars: .sha256, SHA256SUMS-win64.txt, 测试说明-v1.0.9.txt, 交付回执.json
    sidecar_sha = pdir / f"{setup_name}.sha256"
    sidecar_sha.write_text(f"{setup_sha}  {setup_name}\n", encoding="utf-8")
    sidecar_win_man = pdir / release_gate.WIN_MANIFEST_NAME
    sidecar_win_man.write_text(f"{setup_sha}  {setup_name}\n", encoding="utf-8")
    sidecar_guide = pdir / f"测试说明-v{ver}.txt"
    sidecar_guide.write_text(f"COZONE v{ver} 补充测试指引，请按步骤核对。\n", encoding="utf-8")

    res = release_gate.verify_delivery_package(
        version=ver,
        source_root=env["source_root"],  # type: ignore[arg-type]
        pack_dir=pdir,
        install_root=env["install_root"],  # type: ignore[arg-type]
        desktop_dir=env["desktop_dir"],  # type: ignore[arg-type]
        strict_payload=True,
        companion_sha256=str(env["companion_sha256"]),
    )
    assert res["ok"] is True
    assert set(res["sidecars_verified"]) >= {  # type: ignore[arg-type]
        f"{setup_name}.sha256",
        release_gate.WIN_MANIFEST_NAME,
        f"测试说明-v{ver}.txt",
        release_gate.DELIVERY_RECEIPT_NAME,
    }

    # Bad .sha256 sidecar -> MUST fail
    sidecar_sha.write_text("f" * 64 + f"  {setup_name}\n", encoding="utf-8")
    with pytest.raises(release_gate.ReleaseGateError, match="校验|哈希|不匹配"):
        release_gate.verify_delivery_package(
            version=ver,
            source_root=env["source_root"],  # type: ignore[arg-type]
            pack_dir=pdir,
            no_install=True,
            companion_sha256=str(env["companion_sha256"]),
        )
    sidecar_sha.write_text(f"{setup_sha}\n", encoding="utf-8")  # bare 64-hex digest format also supported!

    # Bad SHA256SUMS-win64.txt sidecar -> MUST fail
    sidecar_win_man.write_text("0" * 64 + f"  {setup_name}\n", encoding="utf-8")
    with pytest.raises(release_gate.ReleaseGateError, match="校验|哈希|不匹配"):
        release_gate.verify_delivery_package(
            version=ver,
            source_root=env["source_root"],  # type: ignore[arg-type]
            pack_dir=pdir,
            no_install=True,
            companion_sha256=str(env["companion_sha256"]),
        )
    sidecar_win_man.write_text(f"{setup_sha}  {setup_name}\n", encoding="utf-8")

    # Forbidden word inside 测试说明-v<ver>.txt -> MUST fail
    sidecar_guide.write_text(f"COZONE v{ver} 隐藏工作区 提示\n", encoding="utf-8")
    with pytest.raises(release_gate.ReleaseGateError, match="禁止披露"):
        release_gate.verify_delivery_package(
            version=ver,
            source_root=env["source_root"],  # type: ignore[arg-type]
            pack_dir=pdir,
            no_install=True,
            companion_sha256=str(env["companion_sha256"]),
        )


def test_verify_delivery_report_flag_and_self_test_subcommand(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ver = cozone.__version__
    # 1. Both `--self-test` and `self-test` run full positive + negative ZIP-free matrix cleanly via CLI
    for flag_args, out_name in (
        (["--self-test"], "selftest_flag.json"),
        (["self-test"], "selftest_sub.json"),
    ):
        selftest_report = tmp_path / out_name
        proc_st = subprocess.run(
            [
                PYTHON,
                "-B",
                "-X",
                "utf8",
                str(REPO_ROOT / "tools" / "release_gate.py"),
                *flag_args,
                "--report",
                str(selftest_report),
            ],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=False,
        )
        assert proc_st.returncode == 0, proc_st.stderr or proc_st.stdout
        st_data = json.loads(selftest_report.read_text(encoding="utf-8"))
        assert st_data["ok"] is True
        assert st_data["version"] == ver
        assert st_data["installer"] == f"COZONE-Setup-win64-v{ver}.exe"
        case_names = {c["name"] for c in st_data["cases"]}
        assert {
            "positive_full_delivery",
            "negative_bad_hash",
            "negative_non_pe_installer",
            "negative_stray_zip_in_pack_dir",
            "negative_stray_zip_in_release_dir",
            "negative_missing_file",
            "negative_injected_browser_bridge_json",
            "negative_injected_state_in_payload",
            "negative_wrong_lnk",
            "negative_forbidden_word",
            "negative_forbidden_word_in_receipt",
            "negative_installed_file_drift",
        }.issubset(case_names)
        assert all(c["passed"] for c in st_data["cases"])

    # 2. verify-delivery --report writes audit JSON on BOTH failure and success
    env = _build_synthetic_full_release(tmp_path / "report_case", version=ver, with_shortcut=True)
    fail_report = tmp_path / "reports" / "fail_delivery.json"
    # Installed companion hash will not match real COMPANION_SHA256 -> fails cleanly and writes JSON report
    rc_fail = release_gate.main(
        [
            "verify-delivery",
            "--version",
            ver,
            "--source-root",
            str(env["source_root"]),
            "--pack-dir",
            str(env["pack_dir"]),
            "--install-root",
            str(env["install_root"]),
            "--desktop-dir",
            str(env["desktop_dir"]),
            "--strict-payload",
            "--report",
            str(fail_report),
        ]
    )
    assert rc_fail != 0
    assert fail_report.is_file()
    fail_data = json.loads(fail_report.read_text(encoding="utf-8"))
    assert fail_data["ok"] is False
    assert fail_data["error"]

    ok_report = tmp_path / "reports" / "ok_delivery.json"
    monkeypatch.setattr(release_gate, "COMPANION_SHA256", str(env["companion_sha256"]))
    rc_ok = release_gate.main(
        [
            "verify-delivery",
            "--version",
            ver,
            "--source-root",
            str(env["source_root"]),
            "--pack-dir",
            str(env["pack_dir"]),
            "--install-root",
            str(env["install_root"]),
            "--desktop-dir",
            str(env["desktop_dir"]),
            "--strict-payload",
            "--report",
            str(ok_report),
        ]
    )
    assert rc_ok == 0
    ok_data = json.loads(ok_report.read_text(encoding="utf-8"))
    assert ok_data["ok"] is True
    assert ok_data["version"] == ver
    assert ok_data["installer"] == f"COZONE-Setup-win64-v{ver}.exe"
    assert ok_data["strict_payload_checked"] is True
    assert ok_data["forbidden_state_hits"] == 0
    assert ok_data["forbidden_disclosure_hits"] == 0
    assert ok_data["shortcut"] is not None


def test_user_data_guard_cli_subprocess_roundtrip(tmp_path: Path) -> None:
    root_dir = tmp_path / "cli_root"
    root_dir.mkdir()
    (root_dir / "state.db").write_bytes(b"SQLite format 3\x00dummy")
    baseline = tmp_path / "cli_baseline.json"
    audit = tmp_path / "cli_audit.json"

    p_snap = subprocess.run(
        [
            PYTHON,
            "-B",
            "-X",
            "utf8",
            str(REPO_ROOT / "tools" / "user_data_guard.py"),
            "snapshot",
            "--out",
            str(baseline),
            "--roots",
            f"sample={root_dir}",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    assert p_snap.returncode == 0, p_snap.stderr or p_snap.stdout

    p_ver = subprocess.run(
        [
            PYTHON,
            "-B",
            "-X",
            "utf8",
            str(REPO_ROOT / "tools" / "user_data_guard.py"),
            "verify",
            "--baseline",
            str(baseline),
            "--report",
            str(audit),
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    assert p_ver.returncode == 0, p_ver.stderr or p_ver.stdout
    data = json.loads(audit.read_text(encoding="utf-8"))
    assert data["untouched"] is True
    assert data["checked_files"] == 1


# =====================================================================
# 3. docs/v105-external-test.md contract tests
# =====================================================================


def test_v105_external_test_doc_contract() -> None:
    doc_path = release_gate.resolve_external_test_doc(REPO_ROOT, "1.0.5")
    assert doc_path == REPO_ROOT / "docs" / "v105-external-test.md"
    text = doc_path.read_text(encoding="utf-8")

    # Passes all standard external test doc gates
    release_gate.verify_external_test_doc_content(text, "1.0.5")
    assert release_gate.find_broken_markdown_links(REPO_ROOT, [doc_path]) == []
    assert release_gate.FORBIDDEN_DISCLOSURE_RE.findall(text) == []

    # Required explicit keywords & v1.0.5 hardening coverage
    for kw in (
        "v1.0.5",
        "COZONE-win64-v1.0.5.zip",
        "`1.0.5`",
        '"1.0.5"',
        "电子书",
        "Ctrl+Shift+1 / 2 / 3 / 4 / 5",
        "Start-COZONE-Test.cmd",
        "--test-profile",
        "tasks.json",
        "只读保护",
        "同一目录",
        "obsidian",
        "midnight",
        "alabaster",
        "paper",
        "原子",
        "7",
        "缩放",
        "更新",
    ):
        assert kw in text, f"docs/v105-external-test.md missing keyword: {kw}"


def test_v109_external_test_doc_setup_exe_contract() -> None:
    assert cozone.__version__ == "1.10.0"
    ver = "1.0.9"
    doc_path = release_gate.resolve_external_test_doc(REPO_ROOT, ver)
    assert doc_path == REPO_ROOT / "docs" / "v109-external-test.md"
    text = doc_path.read_text(encoding="utf-8")

    release_gate.verify_external_test_doc_content(text, ver)
    assert release_gate.find_broken_markdown_links(REPO_ROOT, [doc_path]) == []
    assert release_gate.FORBIDDEN_DISCLOSURE_RE.findall(text) == []
    assert f"COZONE-win64-v{ver}.zip" not in text
    assert f"COZONE-win64-lite-v{ver}.zip" not in text

    for kw in (
        f"v{ver}",
        f"COZONE-Setup-win64-v{ver}.exe",
        "SHA256SUMS-win64.txt",
        f"`{ver}`",
        f'"{ver}"',
        "COZONE 最新版",
        "电子书",
        "Ctrl+Shift+1 / 2 / 3 / 4 / 5",
        "Start-COZONE-Test.cmd",
        "--test-profile",
        "tasks.json",
        "只读保护",
        "同一目录",
        "obsidian",
        "midnight",
        "alabaster",
        "paper",
        "自动重启",
    ):
        assert kw in text, f"docs/v109-external-test.md missing keyword: {kw}"


def test_v121_external_test_doc_setup_exe_contract() -> None:
    ver = "1.10.0"
    assert cozone.__version__ == ver
    doc_path = release_gate.resolve_external_test_doc(REPO_ROOT, ver)
    assert doc_path == REPO_ROOT / "docs" / "v1100-external-test.md"
    text = doc_path.read_text(encoding="utf-8")

    release_gate.verify_external_test_doc_content(text, ver)
    assert release_gate.find_broken_markdown_links(REPO_ROOT, [doc_path]) == []
    assert release_gate.FORBIDDEN_DISCLOSURE_RE.findall(text) == []
    assert f"COZONE-win64-v{ver}.zip" not in text
    assert f"COZONE-win64-lite-v{ver}.zip" not in text

    for kw in (
        f"v{ver}",
        f"COZONE-Setup-win64-v{ver}.exe",
        "SHA256SUMS-win64.txt",
        f"`{ver}`",
        f'"{ver}"',
        "COZONE 最新版",
        "电子书",
        "Ctrl+Shift+1 / 2 / 3 / 4 / 5",
        "Start-COZONE-Test.cmd",
        "--test-profile",
        "tasks.json",
        "只读保护",
        "同一目录",
        "obsidian",
        "midnight",
        "alabaster",
        "paper",
        "自动重启",
        "离线缓存",
        "510 MB",
        "MP4",
        "CBZ",
    ):
        assert kw in text, f"docs/v121-external-test.md missing keyword: {kw}"


def test_db_cache_state_blocked_by_config_backup_diagnostics_and_release_gate(tmp_path: Path) -> None:
    from cozone.core import config_backup, diagnostics

    sentinel = "PORTAL_CACHE_STATE_PRIVATE_SENTINEL_114"
    state_name = "db_cache_state.json"

    # 1. release_gate blocks db_cache_state.json and derivative/case variants
    assert state_name in release_gate.FORBIDDEN_STATE_EXACT_NAMES
    flagged = release_gate.find_forbidden_state_files(
        [
            f"COZONE/{state_name}",
            f"COZONE/{state_name}.bak",
            f"nested/{state_name.upper()}",
        ]
    )
    assert len(flagged) == 3

    # 2. config_backup blocks db_cache_state.json on export, inspect, validate, import, and restore
    assert state_name in config_backup._FORBIDDEN_EXACT_NAMES
    assert config_backup._is_forbidden_artifact_name(state_name) is True
    assert config_backup._is_forbidden_artifact_name(state_name.upper()) is True
    assert config_backup._is_forbidden_artifact_name(f"nested/{state_name}") is True

    src_profile = tmp_path / "backup_src"
    src_profile.mkdir(parents=True)
    (src_profile / "settings.json").write_text(json.dumps({"theme": "obsidian"}), encoding="utf-8")
    (src_profile / state_name).write_text(
        json.dumps({"tasks": [{"title": sentinel}]}),
        encoding="utf-8",
    )
    cap_zip = tmp_path / "capsule.zip"
    exported = config_backup.export_migration_capsule(cap_zip, base_dir=src_profile, include_sensitive=False)
    assert state_name not in exported["files"]
    with zipfile.ZipFile(cap_zip, "r") as zf:
        raw_cap = (zf.read("manifest.json") + b"\n" + zf.read("bundle.json")).decode("utf-8")
        assert state_name not in raw_cap
        assert sentinel not in raw_cap

    dst_profile = tmp_path / "backup_dst"
    evil_bundle = {
        "app": "COZONE",
        "schema": 3,
        "files": {
            "settings.json": {"theme": "obsidian"},
            state_name: {"tasks": [{"title": sentinel}]},
        },
    }
    with pytest.raises(ValueError):
        config_backup.validate_export_bundle(evil_bundle)
    with pytest.raises(ValueError):
        config_backup.import_config_bundle(evil_bundle, base_dir=dst_profile)

    evil_zip = tmp_path / "evil_cache_state.zip"
    with zipfile.ZipFile(evil_zip, "w") as zf:
        zf.writestr(
            "bundle.json",
            json.dumps({"app": "COZONE", "schema": 3, "files": {"settings.json": {"theme": "obsidian"}}}),
        )
        zf.writestr(state_name, json.dumps({"tasks": [{"title": sentinel}]}))
    with pytest.raises(ValueError):
        config_backup.inspect_backup(evil_zip)
    with pytest.raises(ValueError):
        config_backup.restore_backup(evil_zip, base_dir=dst_profile)
    assert not dst_profile.exists()

    # 3. diagnostics blocks db_cache_state.json and derivatives everywhere in build_bundle
    assert state_name in diagnostics.NEVER_NAMES
    assert diagnostics.never_bundled(state_name) is True
    assert diagnostics.never_bundled(state_name.upper()) is True
    assert diagnostics.never_bundled(f"nested/{state_name}") is True
    for suf in ("-wal", "-shm", "-journal", ".bak", ".tmp"):
        assert diagnostics.never_bundled(f"{state_name}{suf}") is True

    diag_app = tmp_path / "diag_app"
    (diag_app / "captures" / "demo").mkdir(parents=True)
    (diag_app / "logs" / "2026-12-15").mkdir(parents=True)
    payload_str = json.dumps({"tasks": [{"title": sentinel}]})
    (diag_app / state_name).write_text(payload_str, encoding="utf-8")
    (diag_app / "captures" / "demo" / state_name).write_text(payload_str, encoding="utf-8")
    (diag_app / "logs" / "2026-12-15" / state_name).write_text(payload_str, encoding="utf-8")

    diag_zip = diagnostics.build_bundle(
        tmp_path / "diag_out",
        app_dir=diag_app,
        settings_dict={},
        now=1797336000.0,
    )
    with zipfile.ZipFile(diag_zip, "r") as zf:
        for member in zf.namelist():
            assert state_name not in member.lower()
            assert sentinel.encode("utf-8") not in zf.read(member)
