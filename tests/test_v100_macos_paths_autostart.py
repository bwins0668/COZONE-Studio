"""COZONE v1.0.0 macOS paths, LaunchAgent autostart, App Slimmer & DMG updater unit tests."""
from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path
import platform
import plistlib
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

import pytest

from cozone.core import app_slimmer, app_updater, autostart, legacy_names, settings as S


# ---------------------------------------------------------------------------
# 1. settings.py: macOS Application Support, Caches, Downloads & test isolation
# ---------------------------------------------------------------------------


def test_macos_app_dir_cache_dir_and_downloads_when_appdata_unset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_home = tmp_path / "mac_home"
    fake_home.mkdir(parents=True)

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(Path, "home", staticmethod(lambda: fake_home))
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.delenv("APPDATA", raising=False)
    monkeypatch.delenv("LOCALAPPDATA", raising=False)

    cfg_dir = S.app_dir()
    assert cfg_dir == (fake_home / "Library" / "Application Support").resolve() / "COZONE"
    assert cfg_dir.is_dir()
    assert legacy_names.profile_base() == (fake_home / "Library" / "Application Support").resolve()
    assert legacy_names.profile_directory() == cfg_dir
    assert legacy_names.legacy_profile_directory() == (
        (fake_home / "Library" / "Application Support").resolve() / legacy_names.LEGACY_APP_NAME
    )

    c_dir = S.cache_dir()
    assert c_dir == fake_home / "Library" / "Caches" / "COZONE"

    dl_dir = S.default_download_dir()
    assert dl_dir == fake_home / "Downloads" / "COZONE"

    cfg = S.Settings()
    assert Path(cfg.out_dir) == fake_home / "Downloads" / "COZONE"
    cfg.max_tasks = 9
    cfg.save()
    assert (cfg_dir / "settings.json").is_file()
    reloaded = S.Settings.load()
    assert reloaded.max_tasks == 9


def test_macos_app_dir_honors_appdata_and_localappdata_overrides_first(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home = tmp_path / "mac_home"
    isolated_appdata = tmp_path / "isolated_appdata"
    isolated_local = tmp_path / "isolated_local"
    fake_home.mkdir(parents=True)
    isolated_appdata.mkdir(parents=True)
    isolated_local.mkdir(parents=True)

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(Path, "home", staticmethod(lambda: fake_home))
    monkeypatch.setenv("APPDATA", str(isolated_appdata))
    monkeypatch.setenv("LOCALAPPDATA", str(isolated_local))

    assert S.app_dir() == isolated_appdata.resolve() / "COZONE"
    assert legacy_names.profile_directory() == S.app_dir()
    assert S.cache_dir() == isolated_local.resolve() / "COZONE"
    assert not (fake_home / "Library" / "Application Support" / "COZONE").exists()


def test_macos_home_env_override_without_patching_path_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env_home = tmp_path / "posix_env_home"
    env_home.mkdir(parents=True)

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.delenv("APPDATA", raising=False)
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    monkeypatch.setenv("HOME", str(env_home))

    assert S.app_dir() == env_home / "Library" / "Application Support" / "COZONE"
    assert S.cache_dir() == env_home / "Library" / "Caches" / "COZONE"
    assert S.default_download_dir() == env_home / "Downloads" / "COZONE"


# ---------------------------------------------------------------------------
# 2. autostart.py: macOS LaunchAgents plistlib backend & external test guard
# ---------------------------------------------------------------------------


def test_macos_launch_agent_enable_disable_source_and_frozen(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_home = tmp_path / "mac_user"
    fake_home.mkdir(parents=True)

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(Path, "home", staticmethod(lambda: fake_home))
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.delenv("OG_EXTERNAL_TEST_PROFILE", raising=False)

    assert autostart.LAUNCH_AGENT_LABEL == "com.cozone.app"
    plist_path = autostart._launch_agent_path()
    assert plist_path == fake_home / "Library" / "LaunchAgents" / "com.cozone.app.plist"
    assert autostart.is_enabled() is False
    assert autostart.current_command() == ""

    # Source run
    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.setattr(sys, "executable", "/usr/local/bin/python3")
    assert autostart.set_enabled(True) is True
    assert plist_path.is_file()
    parsed = plistlib.loads(plist_path.read_bytes())
    assert parsed == {
        "Label": "com.cozone.app",
        "ProgramArguments": ["/usr/local/bin/python3", "-m", "cozone", "--tray"],
        "RunAtLoad": True,
        "ProcessType": "Interactive",
    }
    assert autostart.is_enabled() is True
    assert autostart.current_command() == '"/usr/local/bin/python3" -m cozone --tray'

    # Frozen .app run with space in path
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    app_bin = "/Users/Demo User/Applications/COZONE.app/Contents/MacOS/COZONE"
    monkeypatch.setattr(sys, "executable", app_bin)
    assert autostart.set_enabled(True) is True
    parsed_frozen = plistlib.loads(plist_path.read_bytes())
    assert parsed_frozen["ProgramArguments"] == [app_bin, "--tray"]
    assert parsed_frozen["RunAtLoad"] is True
    assert parsed_frozen["ProcessType"] == "Interactive"
    assert autostart.exe_of(autostart.current_command()) == app_bin

    # Disable unlinks plist cleanly; disabling twice stays True
    assert autostart.set_enabled(False) is True
    assert not plist_path.exists()
    assert autostart.is_enabled() is False
    assert autostart.set_enabled(False) is True


def test_macos_launch_agent_refresh_command_on_moved_app(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake_home = tmp_path / "mac_refresh"
    fake_home.mkdir(parents=True)

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(Path, "home", staticmethod(lambda: fake_home))
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.delenv("OG_EXTERNAL_TEST_PROFILE", raising=False)

    old_bin = "/Users/demo/Downloads/COZONE.app/Contents/MacOS/COZONE"
    new_bin = "/Applications/COZONE.app/Contents/MacOS/COZONE"

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", old_bin)
    assert autostart.set_enabled(True) is True

    # Move .app to /Applications -> refresh_command() updates ProgramArguments
    monkeypatch.setattr(sys, "executable", new_bin)
    with caplog.at_level(logging.INFO, logger="cozone.autostart"):
        assert autostart.refresh_command() is True
    updated = plistlib.loads(autostart._launch_agent_path().read_bytes())
    assert updated["ProgramArguments"] == [new_bin, "--tray"]
    assert any("已改为当前版本" in rec.getMessage() for rec in caplog.records)

    # Already up to date -> returns False without rewriting
    assert autostart.refresh_command(True) is False
    # Disabled setting -> does not rewrite
    monkeypatch.setattr(sys, "executable", old_bin)
    assert autostart.refresh_command(False) is False
    # Source run -> never touches LaunchAgent
    monkeypatch.delattr(sys, "frozen", raising=False)
    assert autostart.refresh_command(True) is False


def test_macos_launch_agent_respects_external_test_active_and_invalid_plist(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home = tmp_path / "mac_ext"
    fake_home.mkdir(parents=True)

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(Path, "home", staticmethod(lambda: fake_home))
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setenv("OG_EXTERNAL_TEST_PROFILE", "1")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", "/Applications/COZONE.app/Contents/MacOS/COZONE")

    plist_path = autostart._launch_agent_path()
    assert autostart.set_enabled(True) is False
    assert not plist_path.exists()
    assert autostart.is_enabled() is False
    assert autostart.current_command() == ""
    assert autostart.refresh_command(True) is False
    assert autostart.set_enabled(False) is False

    # Malformed plist when not in external test mode
    monkeypatch.delenv("OG_EXTERNAL_TEST_PROFILE", raising=False)
    plist_path.parent.mkdir(parents=True, exist_ok=True)
    plist_path.write_bytes(b"not-valid-xml-plist")
    assert autostart.is_enabled() is False
    assert autostart.current_command() == ""


# ---------------------------------------------------------------------------
# 3. app_slimmer.py: macOS Caches, SQLite WAL checkpoint/vacuum & LZX note
# ---------------------------------------------------------------------------


def test_app_slimmer_darwin_caches_sqlite_wal_and_windows_only_lzx(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home = tmp_path / "mac_slim"
    fake_home.mkdir(parents=True)

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(Path, "home", staticmethod(lambda: fake_home))
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.delenv("APPDATA", raising=False)
    monkeypatch.delenv("LOCALAPPDATA", raising=False)

    support_dir = S.app_dir()
    caches_dir = S.cache_dir()
    downloads_dir = S.default_download_dir()

    # Protected user files that must NEVER be deleted
    (support_dir / "settings.json").write_text('{"max_tasks": 6}', encoding="utf-8")
    (support_dir / "cookies").mkdir(parents=True, exist_ok=True)
    (support_dir / "cookies" / "youtube.txt").write_text("# cookie", encoding="utf-8")
    downloads_dir.mkdir(parents=True, exist_ok=True)
    (downloads_dir / "movie.mp4").write_bytes(b"USER-MEDIA" * 64)

    # Ephemeral caches under ~/Library/Caches/COZONE
    (caches_dir / "poster_cache").mkdir(parents=True, exist_ok=True)
    (caches_dir / "poster_cache" / "p1.jpg").write_bytes(b"P" * 2048)
    (caches_dir / "epg_cache").mkdir(parents=True, exist_ok=True)
    (caches_dir / "epg_cache" / "guide.xml").write_bytes(b"E" * 1024)
    (caches_dir / "media_temp").mkdir(parents=True, exist_ok=True)
    (caches_dir / "media_temp" / "seg.ts").write_bytes(b"M" * 4096)
    (caches_dir / "loose_http.cache").write_bytes(b"L" * 512)
    (caches_dir / "QtWebEngine").mkdir(parents=True, exist_ok=True)
    (caches_dir / "QtWebEngine" / "blob").write_bytes(b"W" * 1536)

    # SQLite WAL database with reclaimable pages & WAL frames
    db_path = support_dir / "cinema_state.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, payload BLOB);")
        conn.executemany("INSERT INTO items (payload) VALUES (?);", [(b"X" * 4096,) for _ in range(40)])
        conn.commit()
        conn.execute("DELETE FROM items WHERE id > 2;")
        conn.commit()
    finally:
        conn.close()

    # Fake frozen COZONE.app bundle
    fake_app = tmp_path / "COZONE.app"
    fake_bin = fake_app / "Contents" / "MacOS" / "COZONE"
    fake_bin.parent.mkdir(parents=True, exist_ok=True)
    fake_bin.write_bytes(b"\xcf\xfa\xed\xfe" + b"\x00" * 8192)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(fake_bin))

    report = app_slimmer.scan_storage_footprint()
    assert Path(report.install_dir) == fake_app.resolve()
    assert report.poster_cache_bytes == 2048
    assert report.epg_cache_bytes == 1024
    assert report.media_temp_bytes == 4096 + 512
    assert report.webengine_cache_bytes == 1536
    assert report.install_logical_bytes >= 8196

    purged = app_slimmer.purge_ephemeral_caches()
    assert purged["removed_files"] >= 4
    assert "cinema_state.db" in purged["sqlite_databases"]
    assert purged["freed_bytes"] >= 2048 + 1024 + 4096 + 512
    assert not (caches_dir / "poster_cache" / "p1.jpg").exists()
    assert not (caches_dir / "epg_cache" / "guide.xml").exists()
    assert not (caches_dir / "media_temp" / "seg.ts").exists()
    assert not (caches_dir / "loose_http.cache").exists()

    # Protected user state & remaining SQLite rows stay 100% intact
    assert (support_dir / "settings.json").is_file()
    assert (support_dir / "cookies" / "youtube.txt").is_file()
    assert (downloads_dir / "movie.mp4").is_file()
    check_conn = sqlite3.connect(str(db_path))
    try:
        remaining = check_conn.execute("SELECT COUNT(*) FROM items;").fetchone()[0]
        assert remaining == 2
    finally:
        check_conn.close()

    # LZX compact.exe is cleanly reported as Windows-only on macOS
    def forbid_subprocess(*_a, **_kw):
        raise AssertionError("compact.exe must never run on darwin")

    monkeypatch.setattr(subprocess, "run", forbid_subprocess)
    lzx_res = app_slimmer.compress_install_dir_lzx(fake_app)
    assert lzx_res["ok"] is False
    assert lzx_res["supported"] is False
    assert "Windows" in lzx_res["note"] and "macOS" in lzx_res["note"]


# ---------------------------------------------------------------------------
# 4. app_updater.py: arm64 / x86_64 / win64 asset selection & DMG staging
# ---------------------------------------------------------------------------


def _sample_multiplatform_assets(ver: str = "1.0.0") -> list[dict]:
    base = f"https://github.com/{app_updater.GITHUB_REPO}/releases/download/v{ver}"
    names = [
        (f"COZONE-Setup-win64-v{ver}.exe", 180_000_000),
        (f"COZONE-win64-v{ver}.zip", 180_000_000),
        (f"COZONE-win64-lite-v{ver}.zip", 65_000_000),
        (f"COZONE-macos-arm64-v{ver}.dmg", 160_000_000),
        (f"COZONE-macos-arm64-lite-v{ver}.dmg", 58_000_000),
        (f"COZONE-macos-x86_64-v{ver}.dmg", 168_000_000),
        (f"COZONE-macos-x86_64-lite-v{ver}.dmg", 60_000_000),
        ("SHA256SUMS-win64.txt", 512),
        ("SHA256SUMS-macos.txt", 512),
        ("SHA256SUMS-macos-arm64.txt", 256),
        ("SHA256SUMS-macos-x86_64.txt", 256),
    ]
    return [{"name": n, "size": sz, "browser_download_url": f"{base}/{n}"} for n, sz in names]


@pytest.mark.parametrize(
    ("plat", "arch", "variant", "expected_name", "expected_sha_suffix"),
    [
        ("darwin", "arm64", "full", "COZONE-macos-arm64-v1.0.0.dmg", "SHA256SUMS-macos-arm64.txt"),
        ("darwin", "arm64", "lite", "COZONE-macos-arm64-lite-v1.0.0.dmg", "SHA256SUMS-macos-arm64.txt"),
        ("darwin", "x86_64", "full", "COZONE-macos-x86_64-v1.0.0.dmg", "SHA256SUMS-macos-x86_64.txt"),
        ("darwin", "x86_64", "lite", "COZONE-macos-x86_64-lite-v1.0.0.dmg", "SHA256SUMS-macos-x86_64.txt"),
        ("win32", "AMD64", "full", "COZONE-Setup-win64-v1.0.0.exe", "SHA256SUMS-win64.txt"),
        ("win32", "AMD64", None, "COZONE-Setup-win64-v1.0.0.exe", "SHA256SUMS-win64.txt"),
    ],
)
def test_select_release_asset_and_check_latest_across_platforms(
    plat: str,
    arch: str,
    variant: str | None,
    expected_name: str,
    expected_sha_suffix: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assets = _sample_multiplatform_assets("1.0.0")
    selected = app_updater.select_release_asset(assets, variant, sys_platform=plat, machine=arch)
    assert selected is not None
    assert selected["name"] == expected_name

    # Also verify via monkeypatched sys.platform + platform.machine() through check_latest_release
    monkeypatch.setattr(sys, "platform", plat)
    monkeypatch.setattr(platform, "machine", lambda: arch)

    payload = {
        "tag_name": "v1.0.0",
        "html_url": f"https://github.com/{app_updater.GITHUB_REPO}/releases/tag/v1.0.0",
        "body": "### v1.0.0",
        "published_at": "2026-12-03T00:00:00Z",
        "assets": assets,
    }
    info = app_updater.check_latest_release(
        current_version="0.99.0",
        fetcher=lambda url, **_kw: (200, json.dumps(payload).encode("utf-8"), url),
    )
    assert info.update_available is True
    assert info.sha256_url.endswith(expected_sha_suffix)
    picked = info.lite_asset_name if variant == "lite" else info.full_asset_name
    assert picked == expected_name
    if plat == "win32":
        assert info.lite_asset_name == ""
        assert info.lite_asset_url == ""
        assert not info.full_asset_name.lower().endswith(".zip")
        assert app_updater.select_release_asset(assets, "lite", sys_platform="win32", machine="AMD64") is None


def test_windows_rejects_legacy_zip_only_release_and_macos_supports_unified_sha256sums(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = f"https://github.com/{app_updater.GITHUB_REPO}/releases/download/v1.0.0"
    legacy_win_only = [
        {"name": "COZONE-win64-v1.0.0.zip", "size": 180_000_000, "browser_download_url": f"{base}/COZONE-win64-v1.0.0.zip"},
        {"name": "COZONE-win64-lite-v1.0.0.zip", "size": 65_000_000, "browser_download_url": f"{base}/COZONE-win64-lite-v1.0.0.zip"},
        {"name": "SHA256SUMS.txt", "size": 256, "browser_download_url": f"{base}/SHA256SUMS.txt"},
    ]
    assert app_updater.select_release_asset(legacy_win_only, "full", sys_platform="win32", machine="AMD64") is None
    assert app_updater.select_release_asset(legacy_win_only, "lite", sys_platform="win32", machine="AMD64") is None
    assert app_updater.select_release_asset(legacy_win_only, None, sys_platform="win32", machine="AMD64") is None

    # macOS strictly resolves DMG + unified SHA256SUMS-macos.txt when arch-specific manifest is absent
    macos_unified_assets = [
        {"name": "COZONE-Setup-win64-v1.0.0.exe", "size": 180_000_000, "browser_download_url": f"{base}/COZONE-Setup-win64-v1.0.0.exe"},
        {"name": "SHA256SUMS-win64.txt", "size": 128, "browser_download_url": f"{base}/SHA256SUMS-win64.txt"},
        {"name": "COZONE-macos-arm64-v1.0.0.dmg", "size": 160_000_000, "browser_download_url": f"{base}/COZONE-macos-arm64-v1.0.0.dmg"},
        {"name": "COZONE-macos-x86_64-v1.0.0.dmg", "size": 168_000_000, "browser_download_url": f"{base}/COZONE-macos-x86_64-v1.0.0.dmg"},
        {"name": "SHA256SUMS-macos.txt", "size": 256, "browser_download_url": f"{base}/SHA256SUMS-macos.txt"},
    ]
    for arch in ("arm64", "x86_64"):
        monkeypatch.setattr(sys, "platform", "darwin")
        monkeypatch.setattr(platform, "machine", lambda a=arch: a)
        payload = {
            "tag_name": "v1.0.0",
            "html_url": f"https://github.com/{app_updater.GITHUB_REPO}/releases/tag/v1.0.0",
            "body": "### v1.0.0",
            "published_at": "2026-12-03T00:00:00Z",
            "assets": macos_unified_assets,
        }
        info = app_updater.check_latest_release(
            current_version="0.99.0",
            fetcher=lambda url, **_kw: (200, json.dumps(payload).encode("utf-8"), url),
        )
        assert info.full_asset_name == f"COZONE-macos-{arch}-v1.0.0.dmg"
        assert info.sha256_url.endswith("SHA256SUMS-macos.txt")


def test_macos_dmg_ssrf_sha256_mount_selfcheck_and_apply_helpers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(platform, "machine", lambda: "arm64")

    dmg_bytes = b"UDZO-FAKE-DMG-PAYLOAD-V100"
    dmg_sha = hashlib.sha256(dmg_bytes).hexdigest()
    dmg_name = "COZONE-macos-arm64-v1.0.0.dmg"
    sums_bytes = f"{dmg_sha}  {dmg_name}\n".encode("utf-8")

    info = app_updater.AppReleaseInfo(
        version="1.0.0",
        tag_name="v1.0.0",
        html_url="https://github.com/bwins0668/COZONE/releases/tag/v1.0.0",
        body="v1.0.0 macOS GA",
        published_at="2026-12-03T00:00:00Z",
        full_asset_url=f"https://github.com/bwins0668/COZONE/releases/download/v1.0.0/{dmg_name}",
        full_asset_name=dmg_name,
        full_asset_size=len(dmg_bytes),
        lite_asset_url="https://github.com/bwins0668/COZONE/releases/download/v1.0.0/COZONE-macos-arm64-lite-v1.0.0.dmg",
        lite_asset_name="COZONE-macos-arm64-lite-v1.0.0.dmg",
        lite_asset_size=len(dmg_bytes),
        sha256_url="https://github.com/bwins0668/COZONE/releases/download/v1.0.0/SHA256SUMS-macos-arm64.txt",
        update_available=True,
        current_version="0.99.0",
        current_variant="full",
    )

    def _resp(body: bytes, url: str) -> SimpleNamespace:
        return SimpleNamespace(status_code=200, content=body, headers={"Content-Length": str(len(body))}, url=url)

    # 1) Reject untrusted host on .dmg
    untrusted_info = app_updater.AppReleaseInfo(
        **{**info.__dict__, "full_asset_url": f"https://untrusted.example.org/{dmg_name}"}
    )
    with pytest.raises(app_updater.AppUpdateError):
        app_updater.download_and_stage_release(
            untrusted_info,
            variant="full",
            staging_root=tmp_path / "ssrf",
            fetcher=lambda u, **_k: _resp(dmg_bytes, u),
            run_selfcheck=False,
        )

    # 2) Reject SHA256 mismatch on .dmg and delete corrupt .dmg
    def bad_sums_fetcher(url: str, **_kw):
        if "SHA256SUMS" in url:
            return _resp((f"{'a' * 64}  {dmg_name}\n").encode("utf-8"), url)
        return _resp(dmg_bytes, url)

    with pytest.raises(app_updater.AppUpdateError, match="(?i)sha|校验"):
        app_updater.download_and_stage_release(
            info,
            variant="full",
            staging_root=tmp_path / "badsha",
            fetcher=bad_sums_fetcher,
            run_selfcheck=False,
        )
    assert not (tmp_path / "badsha" / "v1.0.0" / dmg_name).exists()

    # 3) Simulate hdiutil attach + bundle copy + hdiutil detach + --selfcheck
    def ok_fetcher(url: str, **_kw):
        if "SHA256SUMS" in url:
            return _resp(sums_bytes, url)
        return _resp(dmg_bytes, url)

    recorded_cmds: list[list[str]] = []

    def fake_macos_run(cmd, **_kw):
        argv = [str(x) for x in cmd]
        recorded_cmds.append(argv)
        prog = argv[0].lower()
        if "hdiutil" in prog and "attach" in argv:
            idx = argv.index("-mountpoint")
            mnt = Path(argv[idx + 1])
            app_bin = mnt / "COZONE.app" / "Contents" / "MacOS" / "COZONE"
            app_bin.parent.mkdir(parents=True, exist_ok=True)
            app_bin.write_bytes(b"\xcf\xfa\xed\xfe-MACHO")
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "ditto" in prog:
            raise FileNotFoundError("use copytree fallback in test")
        if "hdiutil" in prog and "detach" in argv:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "xattr" in prog:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if argv[-1] == "--selfcheck":
            return SimpleNamespace(returncode=0, stdout='{"version":"1.0.0","issues":[]}', stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_macos_run)
    staged_app = app_updater.download_and_stage_release(
        info,
        variant="full",
        staging_root=tmp_path / "stage_ok",
        fetcher=ok_fetcher,
        run_selfcheck=True,
    )
    assert staged_app.name == "COZONE.app"
    assert (staged_app / "Contents" / "MacOS" / "COZONE").is_file()
    assert any("attach" in c for c in recorded_cmds)
    assert any("detach" in c for c in recorded_cmds)
    assert any("--selfcheck" in c for c in recorded_cmds)

    # 4) dry_run apply_staged_update for both COZONE.app and .dmg + handoff_macos_dmg
    app_apply = app_updater.apply_staged_update(
        staged_app,
        version="1.0.0",
        current_exe=Path("/Applications/COZONE.app/Contents/MacOS/COZONE"),
        pid=424242,
        dry_run=True,
    )
    assert app_apply["mode"] == "macos_app"
    assert app_apply["target_dir"] == "/Applications/COZONE.app"
    assert app_apply["target_exe"] == "/Applications/COZONE.app/Contents/MacOS/COZONE"
    assert app_apply["launched"] is False
    sh_bytes = Path(app_apply["script_path"]).read_bytes()
    assert b"\r\n" not in sh_bytes
    assert b"/usr/bin/ditto" in sh_bytes and b"/usr/bin/open" in sh_bytes

    staged_dmg = tmp_path / "stage_ok" / "v1.0.0" / dmg_name
    dmg_apply = app_updater.apply_staged_update(
        staged_dmg,
        version="1.0.0",
        pid=424242,
        dry_run=True,
    )
    assert dmg_apply["mode"] == "macos_dmg"
    dmg_sh = Path(dmg_apply["script_path"]).read_bytes()
    assert b"hdiutil attach" in dmg_sh
    assert b"$MNT_DIR/COZONE.app" in dmg_sh and b"$MNT_DIR/COZONE-Lite.app" in dmg_sh

    handoff = app_updater.handoff_macos_dmg(staged_dmg, dry_run=True)
    assert handoff == {"mode": "dmg_handoff", "dmg_path": str(staged_dmg), "opened": False}


def test_macos_lite_dmg_stages_cozone_lite_app_and_applies_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(platform, "machine", lambda: "arm64")

    lite_bytes = b"UDZO-FAKE-LITE-DMG-V100"
    lite_sha = hashlib.sha256(lite_bytes).hexdigest()
    lite_name = "COZONE-macos-arm64-lite-v1.0.0.dmg"
    sums_bytes = f"{lite_sha}  {lite_name}\n".encode("utf-8")

    info = app_updater.AppReleaseInfo(
        version="1.0.0",
        tag_name="v1.0.0",
        html_url="https://github.com/bwins0668/COZONE/releases/tag/v1.0.0",
        body="v1.0.0 macOS Lite",
        published_at="2026-12-03T00:00:00Z",
        full_asset_url="https://github.com/bwins0668/COZONE/releases/download/v1.0.0/COZONE-macos-arm64-v1.0.0.dmg",
        full_asset_name="COZONE-macos-arm64-v1.0.0.dmg",
        full_asset_size=len(lite_bytes),
        lite_asset_url=f"https://github.com/bwins0668/COZONE/releases/download/v1.0.0/{lite_name}",
        lite_asset_name=lite_name,
        lite_asset_size=len(lite_bytes),
        sha256_url="https://github.com/bwins0668/COZONE/releases/download/v1.0.0/SHA256SUMS-macos-arm64.txt",
        update_available=True,
        current_version="0.99.0",
        current_variant="lite",
    )

    def _resp(body: bytes, url: str) -> SimpleNamespace:
        return SimpleNamespace(status_code=200, content=body, headers={"Content-Length": str(len(body))}, url=url)

    def lite_fetcher(url: str, **_kw):
        if "SHA256SUMS" in url:
            return _resp(sums_bytes, url)
        return _resp(lite_bytes, url)

    def fake_lite_run(cmd, **_kw):
        argv = [str(x) for x in cmd]
        prog = argv[0].lower()
        if "hdiutil" in prog and "attach" in argv:
            idx = argv.index("-mountpoint")
            mnt = Path(argv[idx + 1])
            lite_bin = mnt / "COZONE-Lite.app" / "Contents" / "MacOS" / "COZONE"
            lite_bin.parent.mkdir(parents=True, exist_ok=True)
            lite_bin.write_bytes(b"\xcf\xfa\xed\xfe-MACHO-LITE")
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "ditto" in prog:
            raise FileNotFoundError("use copytree fallback in test")
        if argv[-1] == "--selfcheck":
            return SimpleNamespace(returncode=0, stdout='{"version":"1.0.0","issues":[]}', stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_lite_run)
    staged_lite = app_updater.download_and_stage_release(
        info,
        variant="lite",
        staging_root=tmp_path / "stage_lite",
        fetcher=lite_fetcher,
        run_selfcheck=True,
    )
    assert staged_lite.name == "COZONE-Lite.app"
    assert (staged_lite / "Contents" / "MacOS" / "COZONE").is_file()

    # Default target_app resolves to /Applications/COZONE-Lite.app when current_exe is unset
    lite_apply = app_updater.apply_staged_update(
        staged_lite,
        version="1.0.0",
        current_exe=None,
        pid=424242,
        dry_run=True,
    )
    assert lite_apply["mode"] == "macos_app"
    assert lite_apply["target_dir"] == "/Applications/COZONE-Lite.app"
    assert lite_apply["target_exe"] == "/Applications/COZONE-Lite.app/Contents/MacOS/COZONE"

    # Explicit current_exe inside COZONE-Lite.app also resolves to /Applications/COZONE-Lite.app
    lite_apply_cur = app_updater.apply_staged_update(
        tmp_path / "stage_lite" / "v1.0.0" / lite_name,
        version="1.0.0",
        current_exe=Path("/Applications/COZONE-Lite.app/Contents/MacOS/COZONE"),
        pid=424242,
        dry_run=True,
    )
    assert lite_apply_cur["mode"] == "macos_dmg"
    assert lite_apply_cur["target_dir"] == "/Applications/COZONE-Lite.app"
    lite_sh = Path(lite_apply_cur["script_path"]).read_bytes()
    assert b"$MNT_DIR/COZONE-Lite.app" in lite_sh
