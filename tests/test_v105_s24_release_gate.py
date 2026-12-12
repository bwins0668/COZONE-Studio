"""TDD regression suite for S24: user_data_guard, release_gate v1.0.5 upgrade, and v105 external test doc."""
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

from tools import release_gate

REPO_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable


def _make_clean_v105_readme(extra_current: str = "", extra_history: str = "") -> str:
    return (
        "# COZONE v1.0.5（Windows / macOS）\n\n"
        "当前版本：**v1.0.5**。\n\n"
        "内置 `obsidian`、`midnight`、`alabaster`、`paper` 四套深浅主题。\n\n"
        "### 五大主工作台\n"
        "- **影院**（`Ctrl+Shift+1`）\n"
        "- **直播**（`Ctrl+Shift+2`）\n"
        "- **音乐**（`Ctrl+Shift+3`）\n"
        "- **采集**（`Ctrl+Shift+4`）\n"
        "- **电子书**（`Ctrl+Shift+5`）\n\n"
        "快捷键：`Ctrl+Shift+1 / 2 / 3 / 4 / 5`，隔离启动：`Start-COZONE-Test.cmd` / `--test-profile`。\n"
        "发行包：`COZONE-win64-v1.0.5.zip`。\n"
        f"{extra_current}\n"
        "---\n\n"
        "## 历史版本记录\n\n"
        "### v1.0.5\n\n"
        f"- 持久化与质量加固。{extra_history}\n\n"
        "### v1.0.0\n\n- 跨平台支持。\n\n"
        "### v0.99.0\n\n- 视觉与代理优化。\n\n"
        "### v0.98.0\n\n- 断流与存储优化。\n"
    )


def _make_clean_v105_ext_doc(extra: str = "") -> str:
    return (
        "# COZONE v1.0.5 外测使用说明\n\n"
        "1. 解压 `COZONE-win64-v1.0.5.zip`，双击 `Start-COZONE-Test.cmd` 或执行 `COZONE.exe --test-profile`，"
        "确认当前版本为 `1.0.5`（自检输出 \"1.0.5\"）。\n"
        "2. 按 `Ctrl+Shift+1 / 2 / 3 / 4 / 5` 切换五大工作台，在电子书工作台选择源文件同一目录执行原子导出。\n"
        "3. 锁定 `tasks.json` 时自动进入只读保护模式。\n"
        "4. 切换 `obsidian`、`midnight`、`alabaster`、`paper` 四套主题并检查高分屏缩放。\n"
        f"{extra}\n"
    )


def _build_synthetic_full_release(
    root: Path,
    *,
    version: str = "1.0.5",
    include_runtime_exes: bool = True,
    ffmpeg_name: str = "imageio_ffmpeg/binaries/ffmpeg-win-x86_64-v7.1.exe",
    include_v8_bin: bool = True,
    extra_zip_files: dict[str, bytes] | None = None,
    readme_text: str | None = None,
    ext_doc_text: str | None = None,
    with_shortcut: bool = True,
) -> dict[str, Path]:
    """Construct an isolated synthetic release + portable pack_dir + install/shortcut."""
    source_root = root / "source"
    release_dir = source_root / "release"
    release_dir.mkdir(parents=True, exist_ok=True)
    pack_dir = root / "pack" / f"v{version}"
    pack_dir.mkdir(parents=True, exist_ok=True)
    install_root = root / "programs"
    installed_dir = install_root / "COZONE"
    installed_dir.mkdir(parents=True, exist_ok=True)
    desktop_dir = root / "desktop"
    desktop_dir.mkdir(parents=True, exist_ok=True)

    full_name = f"COZONE-win64-v{version}.zip"
    full_zip = release_dir / full_name

    readme = readme_text if readme_text is not None else _make_clean_v105_readme()
    ext_doc = ext_doc_text if ext_doc_text is not None else _make_clean_v105_ext_doc()

    entries: dict[str, bytes] = {
        "COZONE/COZONE.exe": b"MZ-SYNTHETIC-COZONE-EXE",
        "COZONE/README.md": readme.encode("utf-8"),
        "COZONE/外测说明.md": ext_doc.encode("utf-8"),
        "COZONE/Start-COZONE-Test.cmd": b"@echo off\r\nCOZONE.exe --test-profile\r\n",
        "COZONE/LICENSE": b"GPL-2.0\n",
        "COZONE/THIRD_PARTY_NOTICES.md": b"# Third Party Notices\n",
        "COZONE/_internal/cozone_variant.txt": b"full\n",
    }
    for idx in range(8):
        entries[f"COZONE/_internal/mod_{idx:02d}.dat"] = f"mod-{idx}".encode("utf-8")

    if include_runtime_exes:
        entries[f"COZONE/_internal/{ffmpeg_name}"] = b"MZ-FFMPEG"
        entries["COZONE/_internal/deno/deno.exe"] = b"MZ-DENO"
        entries["COZONE/_internal/PySide6/QtWebEngineProcess.exe"] = b"MZ-QWEP"
    if include_v8_bin:
        entries["COZONE/_internal/PySide6/resources/v8_context_snapshot.bin"] = b"V8SNAP"
    if extra_zip_files:
        entries.update(extra_zip_files)

    with zipfile.ZipFile(full_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for arc, data in sorted(entries.items()):
            zf.writestr(arc, data)

    full_sha = release_gate.sha256_file(full_zip)
    (release_dir / release_gate.WIN_MANIFEST_NAME).write_text(
        f"{full_sha}  {full_name}\n", encoding="utf-8", newline="\n"
    )

    shutil.copy2(full_zip, pack_dir / full_name)
    companion_path = pack_dir / release_gate.COMPANION_NAME
    with zipfile.ZipFile(companion_path, "w", compression=zipfile.ZIP_DEFLATED) as czf:
        czf.writestr("README.txt", "synthetic gpl source companion\n")
    comp_sha = release_gate.sha256_file(companion_path)

    (pack_dir / release_gate.PACK_MANIFEST_NAME).write_text(
        f"{full_sha}  {full_name}\n{comp_sha}  {release_gate.COMPANION_NAME}\n",
        encoding="utf-8",
        newline="\n",
    )
    (pack_dir / "外测说明.md").write_text(ext_doc, encoding="utf-8", newline="\n")
    (pack_dir / "测试说明.txt").write_text(
        f"COZONE v{version} 便携外测说明\n"
        f"包名：{full_name}\n"
        f"启动：Start-COZONE-Test.cmd\n"
        f"校验：SHA256SUMS.txt\n"
        f"源码：{release_gate.COMPANION_NAME}\n",
        encoding="utf-8",
        newline="\n",
    )

    installed_exe = installed_dir / "COZONE.exe"
    installed_exe.write_bytes(b"MZ-SYNTHETIC-COZONE-EXE")
    lnk_path = desktop_dir / "COZONE 最新版.lnk"
    if with_shortcut:
        ps = (
            "$ErrorActionPreference = 'Stop'; "
            "$sh = New-Object -ComObject WScript.Shell; "
            "$s = $sh.CreateShortcut($env:CZ_LNK); "
            "$s.TargetPath = $env:CZ_TGT; "
            "$s.WorkingDirectory = $env:CZ_WD; "
            "$s.Arguments = ''; "
            "$s.Save()"
        )
        env = os.environ.copy()
        env["CZ_LNK"] = str(lnk_path)
        env["CZ_TGT"] = str(installed_exe)
        env["CZ_WD"] = str(installed_dir)
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps],
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr or proc.stdout

    return {
        "source_root": source_root,
        "release_dir": release_dir,
        "full_zip": full_zip,
        "pack_dir": pack_dir,
        "install_root": install_root,
        "installed_exe": installed_exe,
        "desktop_dir": desktop_dir,
        "lnk_path": lnk_path,
        "companion_sha256": comp_sha,  # type: ignore[dict-item]
        "full_sha256": full_sha,  # type: ignore[dict-item]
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
# 2. tools/release_gate.py v1.0.5 upgrade tests
# =====================================================================


def test_prepare_docs_optional_bundle_and_default_repo(tmp_path: Path) -> None:
    # Verify CLI defaults: --repo defaults to REPO_ROOT and --bundle is optional
    parsed = release_gate._build_parser().parse_args(["prepare-docs", "--version", "1.0.5"])
    assert parsed.repo == release_gate.REPO_ROOT
    assert parsed.bundle is None

    fake_repo = tmp_path / "repo"
    (fake_repo / "docs").mkdir(parents=True)
    (fake_repo / "README.md").write_text(_make_clean_v105_readme(), encoding="utf-8")
    shutil.copy2(REPO_ROOT / "docs" / "v105-external-test.md", fake_repo / "docs" / "v105-external-test.md")

    rc = release_gate.main(["prepare-docs", "--repo", str(fake_repo), "--version", "1.0.5"])
    assert rc == 0

    # Broken link in README.md MUST fail repo-only prepare-docs
    (fake_repo / "README.md").write_text(
        _make_clean_v105_readme(extra_current="参考 [缺失文档](docs/does-not-exist.md)。"),
        encoding="utf-8",
    )
    assert release_gate.main(["prepare-docs", "--repo", str(fake_repo), "--version", "1.0.5"]) != 0

    # Forbidden disclosure in README.md current section MUST fail repo-only prepare-docs
    (fake_repo / "README.md").write_text(
        _make_clean_v105_readme(extra_current="测试 隐藏入口 说明。"),
        encoding="utf-8",
    )
    assert release_gate.main(["prepare-docs", "--repo", str(fake_repo), "--version", "1.0.5"]) != 0

    # Clean README + forbidden word in v105 external test doc MUST fail
    (fake_repo / "README.md").write_text(_make_clean_v105_readme(), encoding="utf-8")
    (fake_repo / "docs" / "v105-external-test.md").write_text(
        _make_clean_v105_ext_doc(extra="不要提 五击 进入。"),
        encoding="utf-8",
    )
    assert release_gate.main(["prepare-docs", "--repo", str(fake_repo), "--version", "1.0.5"]) != 0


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
        "search_history.json",
        "tasks.json",
        "tasks_readonly_delta.json",
        "music_last_session.json",
        "library_playback.json",
    ],
)
def test_rejects_forbidden_state_files_in_zip_and_pack_dir(tmp_path: Path, bad_filename: str) -> None:
    # 1. Forbidden file inside ZIP MUST be unconditionally rejected
    env_zip = _build_synthetic_full_release(
        tmp_path / "case_zip",
        extra_zip_files={f"COZONE/{bad_filename}": b"secret-state"},
        with_shortcut=False,
    )
    with pytest.raises(release_gate.ReleaseGateError, match="禁止|状态|机密"):
        release_gate.verify_zip_archive_and_folder_parity(env_zip["full_zip"], "1.0.5")

    # 2. Forbidden file inside portable pack_dir MUST be unconditionally rejected
    env_pack = _build_synthetic_full_release(tmp_path / "case_pack", with_shortcut=False)
    injected = env_pack["pack_dir"] / bad_filename
    injected.parent.mkdir(parents=True, exist_ok=True)
    injected.write_bytes(b"secret-state")
    with pytest.raises(release_gate.ReleaseGateError, match="禁止|状态|机密"):
        release_gate.verify_delivery_package(
            version="1.0.5",
            source_root=env_pack["source_root"],
            pack_dir=env_pack["pack_dir"],
            no_install=True,
            companion_sha256=str(env_pack["companion_sha256"]),
        )


def test_strict_payload_runtime_executables_and_v8_snapshot_allowlist(tmp_path: Path) -> None:
    # 1. Valid real-style full ZIP (with ffmpeg-win-x86_64-v7.1.exe + v8_context_snapshot.bin) PASSES
    ok_env = _build_synthetic_full_release(tmp_path / "ok_real", with_shortcut=False)
    info = release_gate.verify_zip_archive_and_folder_parity(ok_env["full_zip"], "1.0.5", strict_payload=True)
    assert info["strict_payload_checked"] is True
    assert set(info["runtime_executables"].keys()) == {"COZONE.exe", "ffmpeg.exe", "deno.exe", "QtWebEngineProcess.exe"}  # type: ignore[union-attr]

    # 2. Also accepts plain ffmpeg.exe basename
    ok_plain = _build_synthetic_full_release(tmp_path / "ok_plain", ffmpeg_name="ffmpeg.exe", with_shortcut=False)
    info2 = release_gate.verify_zip_archive_and_folder_parity(ok_plain["full_zip"], "1.0.5", strict_payload=True)
    assert info2["strict_payload_checked"] is True

    # 3. Missing runtime executables -> rejected both under strict_payload=True AND auto-detected real full ZIP
    missing_env = _build_synthetic_full_release(
        tmp_path / "missing_exes",
        include_runtime_exes=False,
        with_shortcut=False,
    )
    with pytest.raises(release_gate.ReleaseGateError, match="运行时可执行文件"):
        release_gate.verify_zip_archive_and_folder_parity(missing_env["full_zip"], "1.0.5", strict_payload=True)
    # Auto-detect (cozone_variant.txt == full) also catches missing runtime exes!
    with pytest.raises(release_gate.ReleaseGateError, match="运行时可执行文件"):
        release_gate.verify_zip_archive_and_folder_parity(missing_env["full_zip"], "1.0.5")


@pytest.mark.parametrize("word", ["JavDB", "五击", "五次", "连点", "隐藏入口", "隐藏工作区"])
def test_forbidden_disclosure_scan_in_zip_and_pack_dir(tmp_path: Path, word: str) -> None:
    # 1. Inside ZIP 外测说明.md
    env1 = _build_synthetic_full_release(
        tmp_path / f"zip_{word}",
        ext_doc_text=_make_clean_v105_ext_doc(extra=f"此处误写 {word} 词条。"),
        with_shortcut=False,
    )
    with pytest.raises(release_gate.ReleaseGateError, match="禁止披露"):
        release_gate.verify_zip_archive_and_folder_parity(env1["full_zip"], "1.0.5")

    # 2. Inside pack_dir 测试说明.txt
    env2 = _build_synthetic_full_release(tmp_path / f"pack_{word}", with_shortcut=False)
    guide = env2["pack_dir"] / "测试说明.txt"
    guide.write_text(guide.read_text(encoding="utf-8") + f"\n泄露：{word}\n", encoding="utf-8")
    with pytest.raises(release_gate.ReleaseGateError, match="禁止披露"):
        release_gate.verify_delivery_package(
            version="1.0.5",
            source_root=env2["source_root"],
            pack_dir=env2["pack_dir"],
            no_install=True,
            companion_sha256=str(env2["companion_sha256"]),
        )


def test_sidecar_sha256_manifest_and_versioned_guide_checks(tmp_path: Path) -> None:
    env = _build_synthetic_full_release(tmp_path / "sidecars", with_shortcut=True)
    pdir = env["pack_dir"]
    full_name = "COZONE-win64-v1.0.5.zip"
    full_sha = str(env["full_sha256"])

    # Valid sidecars: .sha256, SHA256SUMS-win64.txt, 测试说明-v1.0.5.txt
    sidecar_sha = pdir / f"{full_name}.sha256"
    sidecar_sha.write_text(f"{full_sha}  {full_name}\n", encoding="utf-8")
    sidecar_win_man = pdir / release_gate.WIN_MANIFEST_NAME
    sidecar_win_man.write_text(f"{full_sha}  {full_name}\n", encoding="utf-8")
    sidecar_guide = pdir / "测试说明-v1.0.5.txt"
    sidecar_guide.write_text("COZONE v1.0.5 补充测试指引，请按步骤核对。\n", encoding="utf-8")

    res = release_gate.verify_delivery_package(
        version="1.0.5",
        source_root=env["source_root"],
        pack_dir=pdir,
        install_root=env["install_root"],
        desktop_dir=env["desktop_dir"],
        strict_payload=True,
        companion_sha256=str(env["companion_sha256"]),
    )
    assert res["ok"] is True
    assert set(res["sidecars_verified"]) >= {f"{full_name}.sha256", release_gate.WIN_MANIFEST_NAME, "测试说明-v1.0.5.txt"}  # type: ignore[arg-type]

    # Bad .sha256 sidecar -> MUST fail
    sidecar_sha.write_text("f" * 64 + f"  {full_name}\n", encoding="utf-8")
    with pytest.raises(release_gate.ReleaseGateError, match="校验|哈希|不匹配"):
        release_gate.verify_delivery_package(
            version="1.0.5",
            source_root=env["source_root"],
            pack_dir=pdir,
            no_install=True,
            companion_sha256=str(env["companion_sha256"]),
        )
    sidecar_sha.write_text(f"{full_sha}\n", encoding="utf-8")  # bare 64-hex digest format also supported!

    # Bad SHA256SUMS-win64.txt sidecar -> MUST fail
    sidecar_win_man.write_text("0" * 64 + f"  {full_name}\n", encoding="utf-8")
    with pytest.raises(release_gate.ReleaseGateError, match="校验|哈希|不匹配"):
        release_gate.verify_delivery_package(
            version="1.0.5",
            source_root=env["source_root"],
            pack_dir=pdir,
            no_install=True,
            companion_sha256=str(env["companion_sha256"]),
        )
    sidecar_win_man.write_text(f"{full_sha}  {full_name}\n", encoding="utf-8")

    # Forbidden word inside 测试说明-v1.0.5.txt -> MUST fail
    sidecar_guide.write_text("COZONE v1.0.5 隐藏工作区 提示\n", encoding="utf-8")
    with pytest.raises(release_gate.ReleaseGateError, match="禁止披露"):
        release_gate.verify_delivery_package(
            version="1.0.5",
            source_root=env["source_root"],
            pack_dir=pdir,
            no_install=True,
            companion_sha256=str(env["companion_sha256"]),
        )


def test_verify_delivery_report_flag_and_self_test_subcommand(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. self-test subcommand runs full positive + negative matrix cleanly (also via CLI subprocess)
    selftest_report = tmp_path / "selftest.json"
    proc_st = subprocess.run(
        [PYTHON, "-B", "-X", "utf8", str(REPO_ROOT / "tools" / "release_gate.py"), "self-test", "--report", str(selftest_report)],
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
    case_names = {c["name"] for c in st_data["cases"]}
    assert {
        "positive_full_delivery",
        "negative_bad_hash",
        "negative_missing_file",
        "negative_injected_browser_bridge_json",
        "negative_wrong_lnk",
        "negative_forbidden_word",
    }.issubset(case_names)
    assert all(c["passed"] for c in st_data["cases"])

    # 2. verify-delivery --report writes audit JSON on BOTH success and failure
    env = _build_synthetic_full_release(tmp_path / "report_case", with_shortcut=True)
    fail_report = tmp_path / "reports" / "fail_delivery.json"
    rc_fail = release_gate.main(
        [
            "verify-delivery",
            "--version",
            "1.0.5",
            "--source-root",
            str(env["source_root"]),
            "--pack-dir",
            str(env["pack_dir"]),
            "--no-install",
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
            "1.0.5",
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
    assert ok_data["version"] == "1.0.5"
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
