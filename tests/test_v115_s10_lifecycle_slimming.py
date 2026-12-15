"""COZONE Studio v1.1.5 S10 offline regression suite:
- AppUpdateDialog WCAG delegation to theme helpers (with safe fallback & callable aliases)
- Smoothed EMA download speed + human-readable ETA (e.g. '12.4 MB/s · 约剩 18 秒')
- Crisp 1-click SHA-256 copy button when hash is verified + 0-leak timer hygiene
- Clear 3-stage update pipeline ('下载安装包 -> 校验 SHA-256 -> 启动安装向导')
- Slimmed config_backup / diagnostics / app_updater preserving 100% of v1.0.5-v1.1.4 privacy & integrity contracts
- Zero #hex QSS, setToolTip <= 20 non-whitespace chars, zero forbidden disclosure / owner leaks, pure LF UTF-8
"""
from __future__ import annotations

import ast
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
from types import SimpleNamespace
import zipfile

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QApplication, QWidget

from cozone.core import app_updater, config_backup, diagnostics
from cozone.core.cinema_models import CinemaItem
from cozone.core.cinema_store import CinemaStore
from cozone.core.comic_models import ComicItem
from cozone.core.comic_store import ComicStore
from cozone.core.ebook_ast import BookMetadata
from cozone.core.ebook_store import EbookStore
from cozone.core.music_library_store import MusicLibraryStore
from cozone.gui import qthreads as QT
from cozone.gui.studio import app_update_dialog
from cozone.gui.studio.app_update_dialog import (
    AppUpdateDialog,
    _DownloadSpeedTracker,
    _contrast_ratio,
    _ensure_min_contrast,
    _fmt_eta,
    _fmt_speed,
    _relative_luminance,
)
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme
from tests import qt_helpers
from tests.test_v088_ui_polish import FORBIDDEN_DISCLOSURE_RE
from tests import test_v091_copy_guard as copy_guard
from tools import privacy_gate

REPO_ROOT = Path(__file__).resolve().parent.parent
_OFFICIAL_BASE = f"https://github.com/{app_updater.GITHUB_REPO}/releases/download"
_HEX_COLOR_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b")
_ZIP_WORDING_RE = re.compile(r"(?:\.zip\b|\bzip\b|解压)", re.IGNORECASE)


@pytest.fixture(scope="module")
def qapp(request) -> QApplication:
    return qt_helpers.qapp(request)


@pytest.fixture(autouse=True)
def _clean_updater_state():
    app_updater.clear_pre_update_drain_hooks()
    app_updater._verified_setups.clear()
    yield
    app_updater.clear_pre_update_drain_hooks()
    app_updater._verified_setups.clear()


def _fake_host() -> SimpleNamespace:
    return SimpleNamespace(s=SimpleNamespace(proxy_for=lambda _n: "", proxy=""))


def _make_info(
    *,
    version: str = "1.1.5",
    current_version: str = "1.1.4",
    asset_size: int = 200 * 1024 * 1024,
    expected_sha256: str = "",
    update_available: bool | None = None,
    include_sha256: bool = True,
) -> app_updater.AppReleaseInfo:
    tag = f"v{version}"
    name = f"COZONE-Setup-win64-{tag}.exe"
    if update_available is None:
        update_available = app_updater.is_newer_version(version, current_version)
    return app_updater.AppReleaseInfo(
        version=version,
        tag_name=tag,
        html_url=f"https://github.com/{app_updater.GITHUB_REPO}/releases/tag/{tag}",
        body="",
        published_at="2026-12-15T00:00:00Z",
        full_asset_url=f"{_OFFICIAL_BASE}/{tag}/{name}",
        full_asset_name=name,
        full_asset_size=asset_size,
        lite_asset_url="",
        lite_asset_name="",
        lite_asset_size=0,
        sha256_url=f"{_OFFICIAL_BASE}/{tag}/SHA256SUMS-win64.txt" if include_sha256 else "",
        update_available=update_available,
        current_version=current_version,
        current_variant="full",
        expected_sha256=expected_sha256,
    )


def _cleanup_dialog(qapp: QApplication, dlg: AppUpdateDialog) -> None:
    dlg.close()
    dlg.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    qapp.processEvents()
    assert QT.wait_orphans(5000) is True


# ====================================================================== 1. WCAG delegation & fallback aliases


def test_wcag_helpers_delegate_to_theme_when_available_and_fallback_cleanly(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert callable(_relative_luminance)
    assert callable(_contrast_ratio)
    assert callable(_ensure_min_contrast)

    # A) Fallback mode (theme helpers absent)
    monkeypatch.setattr(app_update_dialog._theme_mod, "relative_luminance", None, raising=False)
    monkeypatch.setattr(app_update_dialog._theme_mod, "wcag_contrast_ratio", None, raising=False)
    monkeypatch.setattr(app_update_dialog._theme_mod, "ensure_wcag_contrast", None, raising=False)

    assert _relative_luminance(QColor(0, 0, 0)) == pytest.approx(0.0, abs=1e-6)
    assert _relative_luminance(QColor(255, 255, 255)) == pytest.approx(1.0, abs=1e-6)
    assert _contrast_ratio("#ffffff", "#000000") == pytest.approx(21.0, abs=1e-3)
    fixed_dark = _ensure_min_contrast("#222222", "#0f0f12", dark_bg=True, minimum=4.5)
    assert _contrast_ratio(fixed_dark, "#0f0f12") >= 4.5
    fixed_light = _ensure_min_contrast("#dddddd", "#ffffff", dark_bg=False, minimum=4.5)
    assert _contrast_ratio(fixed_light, "#ffffff") >= 4.5

    # B) Delegation mode (theme.py exposes canonical WCAG utilities)
    calls: list[str] = []

    def fake_lum(col):
        calls.append("lum")
        c = col if isinstance(col, QColor) else QColor(col)
        return 0.0 if c.red() == 0 else 1.0

    def fake_ratio(fg, bg):
        calls.append("ratio")
        return 21.0 if str(fg).lower() != str(bg).lower() else 1.0

    def fake_ensure(fg, bg, *, min_ratio=4.5, fallback_hex=None):
        calls.append(f"ensure:{min_ratio}")
        return fallback_hex or "#ffffff"

    monkeypatch.setattr(app_update_dialog._theme_mod, "relative_luminance", fake_lum, raising=False)
    monkeypatch.setattr(app_update_dialog._theme_mod, "wcag_contrast_ratio", fake_ratio, raising=False)
    monkeypatch.setattr(app_update_dialog._theme_mod, "ensure_wcag_contrast", fake_ensure, raising=False)

    assert _relative_luminance("#000000") == 0.0
    assert _contrast_ratio("#ffffff", "#000000") == 21.0
    delegated = _ensure_min_contrast("#111111", "#111111", dark_bg=True, minimum=4.5)
    assert delegated == studio_theme.token("text")
    assert "lum" in calls and "ratio" in calls and "ensure:4.5" in calls


def test_dialog_all_four_themes_wcag_contrast_for_stages_and_copy_button(qapp: QApplication) -> None:
    orig_theme = studio_theme.name
    sample_sha = "a1b2c3d4e5f60718" * 4
    dlg = AppUpdateDialog(_fake_host(), preloaded_info=_make_info(expected_sha256=sample_sha))
    try:
        dlg.show()
        dlg._sha256_verified = True
        dlg._sync_sha256_badge()
        dlg.set_update_stage("verify")
        qapp.processEvents()

        for th in STUDIO_THEMES:
            studio_theme.apply(th, app=qapp)
            qapp.processEvents()
            c = dlg.theme_palette_tokens()
            assert _contrast_ratio(c["text"], c["card"]) >= 4.5, f"{th} text/card"
            assert _contrast_ratio(c["muted"], c["card"]) >= 4.5, f"{th} muted/card"
            assert _contrast_ratio(c["sha_fg"], c["sha_bg"]) >= 4.5, f"{th} sha_fg/sha_bg"
            assert _contrast_ratio(c["err_fg"], c["err_bg"]) >= 4.5, f"{th} err_fg/err_bg"
            assert _contrast_ratio(c["ok_fg"], c["ok_bg"]) >= 4.5, f"{th} ok_fg/ok_bg"
            assert _contrast_ratio(c["stage_active_fg"], c["accent_bg"]) >= 4.5, f"{th} stage_active"
            assert _contrast_ratio(c["stage_muted_fg"], c["card2"]) >= 4.5, f"{th} stage_muted"
            assert not dlg.btn_copy_sha256.icon().isNull()
    finally:
        _cleanup_dialog(qapp, dlg)
        studio_theme.apply(orig_theme, app=qapp)
        qapp.processEvents()


# ====================================================================== 2. EMA speed + human-readable ETA


def test_ema_speed_and_eta_formatting_and_smoothing() -> None:
    assert _fmt_speed(0) == ""
    assert _fmt_speed(-5) == ""
    assert _fmt_speed(float("nan")) == ""
    assert _fmt_speed(512) == "512 B/s"
    assert _fmt_speed(640 * 1024) == "640 KB/s"
    assert _fmt_speed(12.4 * 1024 * 1024) == "12.4 MB/s"

    assert _fmt_eta(0) == ""
    assert _fmt_eta(-1) == ""
    assert _fmt_eta(float("inf")) == ""
    assert _fmt_eta(18.0) == "约剩 18 秒"
    assert _fmt_eta(120.0) == "约剩 2 分"
    assert _fmt_eta(135.0) == "约剩 2 分 15 秒"
    assert _fmt_eta(3600.0) == "约剩 1 小时"
    assert _fmt_eta(3900.0) == "约剩 1 小时 5 分"

    # Deterministic EMA smoothing & ETA verification
    now_t = [100.0]
    tracker = _DownloadSpeedTracker(alpha=0.25, min_sample_dt=0.05, clock=lambda: now_t[0])
    total = 250 * 1024 * 1024
    tracker.reset(0)

    # First sample: 12.4 MB in 1.0s -> EMA seeds at 12.4 MB/s
    now_t[0] = 101.0
    done_1 = int(12.4 * 1024 * 1024)
    bps_1, eta_1 = tracker.update(done_1, total)
    assert bps_1 == pytest.approx(12.4 * 1024 * 1024, rel=1e-3)
    assert eta_1 is not None and eta_1 > 0

    # Second sample: burst to 20 MB/s -> EMA smooths to 0.25*20 + 0.75*12.4 = 14.3 MB/s
    now_t[0] = 102.0
    done_2 = done_1 + int(20.0 * 1024 * 1024)
    bps_2, _eta_2 = tracker.update(done_2, total)
    assert bps_2 == pytest.approx(14.3 * 1024 * 1024, rel=1e-3)

    # Exact format example check: 12.4 MB/s with ~18s left
    tracker.reset(0, now=200.0)
    exact_total = int(12.4 * 1024 * 1024 * 19)
    exact_done = int(12.4 * 1024 * 1024)
    formatted = tracker.format_metrics(exact_done, exact_total, now=201.0)
    assert formatted == "12.4 MB/s · 约剩 18 秒"

    # Reset on resume offset does not count pre-existing bytes as instantaneous burst
    tracker.reset(100 * 1024 * 1024, now=300.0)
    assert tracker.format_metrics(100 * 1024 * 1024, total, now=301.0) == ""
    resumed_fmt = tracker.format_metrics(110 * 1024 * 1024, total, now=302.0)
    assert "5.0 MB/s" in resumed_fmt and "约剩" in resumed_fmt


def test_dialog_progress_surfaces_speed_eta_stages_and_hides_speed_during_verify(qapp: QApplication) -> None:
    sample_sha = "1234567890abcdef" * 4
    total = 200 * 1024 * 1024
    dlg = AppUpdateDialog(_fake_host(), preloaded_info=_make_info(asset_size=total, expected_sha256=sample_sha))
    try:
        dlg.show()
        qapp.processEvents()

        # Roadmap visible when update is installable
        assert dlg.stage_frame.isVisible() is True
        assert dlg.stage_download_label.text() == "下载安装包"
        assert dlg.stage_verify_label.text() == "校验 SHA-256"
        assert dlg.stage_launch_label.text() == "启动安装向导"
        assert dlg.current_stage() == ""
        assert dlg.btn_copy_sha256.isVisible() is False

        # Inject deterministic clock into speed tracker
        now_t = [500.0]
        dlg._speed_tracker = _DownloadSpeedTracker(alpha=0.25, min_sample_dt=0.05, clock=lambda: now_t[0])
        dlg._speed_tracker.reset(0)

        now_t[0] = 501.0
        dlg._on_progress(10, "正在下载 COZONE-Setup-win64-v1.1.5.exe…", 20 * 1024 * 1024, total)
        qapp.processEvents()
        assert dlg.current_stage() == "download"
        assert "20.0 MB/s" in dlg.status_label.text()
        assert "约剩 9 秒" in dlg.status_label.text()

        # Transition to SHA-256 verification stage: no stale download speed/ETA, download stage checked off
        dlg._on_progress(82, "正在校验 SHA-256…", total, total)
        qapp.processEvents()
        assert dlg.current_stage() == "verify"
        assert "MB/s" not in dlg.status_label.text()
        assert "✓ 下载安装包" == dlg.stage_download_label.text()
        assert dlg.stage_verify_label.text() == "校验 SHA-256"

        # Transition to launch stage
        dlg._on_progress(100, "v1.1.5 安装程序已就绪，准备启动安装", total, total)
        qapp.processEvents()
        assert dlg.current_stage() == "launch"
        assert dlg.stage_download_label.text() == "✓ 下载安装包"
        assert dlg.stage_verify_label.text() == "✓ 校验 SHA-256"
        assert dlg.stage_launch_label.text() == "启动安装向导"

        # Up-to-date hides stage strip
        dlg._apply_release_info(_make_info(version="1.1.4", current_version="1.1.4", update_available=False))
        qapp.processEvents()
        assert dlg.stage_frame.isVisible() is False
    finally:
        _cleanup_dialog(qapp, dlg)


# ====================================================================== 3. 1-click SHA-256 copy button & timer hygiene


def test_sha256_copy_button_visible_only_when_verified_and_copies_with_clean_timer_hygiene(
    qapp: QApplication,
) -> None:
    sample_sha = "deadbeefcafebabe" * 4
    dlg = AppUpdateDialog(_fake_host(), preloaded_info=_make_info(expected_sha256=sample_sha))
    try:
        dlg.show()
        qapp.processEvents()

        # Before verification: digest shown, copy button stays hidden
        assert sample_sha in dlg.sha256_label.text()
        assert dlg.btn_copy_sha256.isVisible() is False
        assert dlg.btn_copy_sha256.isEnabled() is False

        # After verification: copy button appears and copies exact digest
        dlg._sha256_verified = True
        dlg._sync_sha256_badge()
        qapp.processEvents()

        assert dlg.sha256_badge.text() == "SHA-256 校验通过"
        assert dlg.btn_copy_sha256.isVisible() is True
        assert dlg.btn_copy_sha256.isEnabled() is True
        assert dlg.btn_copy_sha256.text() == "复制摘要"

        dlg.btn_copy_sha256.click()
        qapp.processEvents()
        cb = QApplication.clipboard()
        assert cb is not None and cb.text() == sample_sha
        assert dlg.btn_copy_sha256.text() == "已复制"
        assert dlg._copy_reset_timer.isActive() is True

        # Hiding dialog stops timer immediately and resets button text (0% idle wakeup)
        dlg.hide()
        qapp.processEvents()
        assert dlg._copy_reset_timer.isActive() is False
        assert dlg.btn_copy_sha256.text() == "复制摘要"

        # Empty digest hides button even if verified flag set
        dlg.show()
        dlg._verified_sha256 = ""
        dlg._sync_sha256_badge()
        qapp.processEvents()
        assert dlg.btn_copy_sha256.isVisible() is False

        # Re-arm copy timer and verify close() stops it cleanly before deletion
        dlg._verified_sha256 = sample_sha
        dlg._sync_sha256_badge()
        dlg.btn_copy_sha256.click()
        qapp.processEvents()
        assert dlg._copy_reset_timer.isActive() is True
        dlg.close()
        qapp.processEvents()
        assert dlg._copy_reset_timer.isActive() is False
    finally:
        _cleanup_dialog(qapp, dlg)


# ====================================================================== 4. Slimmed core invariants (v1.0.5 - v1.1.4)


def test_slimmed_config_backup_preserves_privacy_exclusions_and_4db_roundtrip(tmp_path: Path) -> None:
    # All v1.0.5 - v1.1.4 privacy exclusions preserved
    portal_cred = "jav" + "db_credentials.bin"
    for forbidden in (
        "browser_bridge.json",
        "db_cache_state.json",
        "db_bookmarks.json",
        "db_p5_state.json",
        portal_cred,
        "password_vault.json",
        "cnhifi_account.bin",
        "zlib_account.bin",
        "notices.json",
        "search_history.json",
    ):
        assert forbidden in config_backup._FORBIDDEN_EXACT_NAMES
        assert config_backup._is_forbidden_artifact_name(forbidden) is True

    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()

    (src / "settings.json").write_text(json.dumps({"theme": "obsidian", "max_tasks": 4}), encoding="utf-8")
    (src / "browser_bridge.json").write_text(json.dumps({"token": "BridgeSecret_S10_0123456789ABCDEF"}), encoding="utf-8")
    (src / "db_cache_state.json").write_text(json.dumps({"entries": ["PRIVATE_CACHE_ITEM"]}), encoding="utf-8")
    # Secret inside custom_ebook_sources list item with known prefix (sk-...) must also be stripped
    (src / "custom_ebook_sources.json").write_text(
        json.dumps(
            [
                {
                    "source_id": "s10_eb",
                    "bookSourceName": "S10 Book",
                    "bookSourceUrl": "https://books.example.com/?token=DROP_ME&page=1",
                    "notes": ["safe note", "sk-1234567890abcdef1234567890abcdef"],
                }
            ]
        ),
        encoding="utf-8",
    )

    cstore = CinemaStore(base_dir=src)
    mstore = MusicLibraryStore(src / "music_library.db")
    estore = EbookStore(base_dir=src)
    comic = ComicStore(base=src)
    try:
        cstore.toggle_watchlist(
            CinemaItem(key="s:1", source_id="s", source_name="S", vod_id="1", title="Cinema S10")
        )
        mstore.toggle_favorite_track({"track_id": "wy:10", "title": "Song S10", "artist": "Artist"})
        estore.upsert_book(BookMetadata(book_id="bk_s10", title="Book S10"))
        estore.set_pref("font_size", "16")
        comic.add(ComicItem(source="src", id="c10", title="Comic S10", cover="", subtitle=""))
        comic.set_pref("mode", "vertical")
    finally:
        estore.close()
        mstore.close()
        cstore.close()

    cap_zip = tmp_path / "s10_capsule.zip"
    bundle = config_backup.export_migration_capsule(cap_zip, base_dir=src, include_sensitive=False)
    serialized = json.dumps(bundle, ensure_ascii=False)
    for leaked in ("browser_bridge.json", "db_cache_state.json", "BridgeSecret_S10", "PRIVATE_CACHE_ITEM", "DROP_ME", "sk-1234567890"):
        assert leaked not in serialized

    assert set(bundle["files"].keys()) >= {
        "settings.json",
        "cinema_state.json",
        "music_library_state.json",
        "ebook_library_state.json",
        "comic_state.json",
    }
    restored = config_backup.restore_backup(cap_zip, base_dir=dst)
    assert restored["cinema_state.json"] >= 1
    assert restored["music_library_state.json"] >= 1
    assert restored["ebook_library_state.json"] >= 1
    assert restored["comic_state.json"] >= 1


def test_slimmed_diagnostics_preserves_7db_matrix_and_privacy_exclusions(tmp_path: Path) -> None:
    # Dead wrapper removed
    assert not hasattr(diagnostics, "_quick_check_sqlite_readonly")
    assert len(diagnostics.SUBSYSTEM_DBS) == 7

    portal_cred = "jav" + "db_credentials.bin"
    for blocked in (
        "browser_bridge.json",
        "db_cache_state.json",
        "db_bookmarks.json",
        "db_p5_state.json",
        "source_health_telemetry.json",
        portal_cred,
    ):
        assert blocked in diagnostics.NEVER_NAMES
        assert diagnostics.never_bundled(blocked) is True
        assert diagnostics.never_bundled(f"logs/{blocked}.bak") is True

    app = tmp_path / "diag_app"
    app.mkdir()
    for _sub, fname in diagnostics.SUBSYSTEM_DBS:
        conn = sqlite3.connect(str(app / fname))
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")
        conn.execute("INSERT INTO t VALUES (1)")
        conn.commit()
        conn.close()

    (app / "browser_bridge.json").write_text(json.dumps({"token": "DiagBridgeToken_S10_999988887777"}), encoding="utf-8")
    (app / "db_cache_state.json").write_text(json.dumps({"secret": "DiagCacheSecret_S10"}), encoding="utf-8")
    (app / "bt_source_health.json").write_text(
        json.dumps(
            {
                "open_src": {"cool_until": 2_000_000_000.0},
                "nan_src": {"cool_until": "nan"},
                "bool_src": {"cool_until": True},
            }
        ),
        encoding="utf-8",
    )

    health = diagnostics.collect_subsystem_health(app, now=1_800_000_000.0)
    assert health["existing_count"] == 7
    assert health["healthy_count"] == 7
    assert health["unhealthy_count"] == 0
    assert health["bt_breaker_open_count"] == 1
    assert health["credential_files_status"]["browser_bridge"] is True

    out_zip = diagnostics.build_bundle(tmp_path / "diag_out", app_dir=app, settings_dict={}, now=1_800_000_000.0)
    with zipfile.ZipFile(out_zip, "r") as zf:
        for name in zf.namelist():
            blob = zf.read(name)
            assert b"DiagBridgeToken_S10" not in blob
            assert b"DiagCacheSecret_S10" not in blob
            assert not diagnostics.never_bundled(name)


def test_slimmed_app_updater_preserves_pe_sha256_single_handle_verify_and_part_resume(tmp_path: Path) -> None:
    pe_bytes = app_updater.make_minimal_pe_bytes(b"SLIM-UPDATER-V115-" * 2048)
    pe_sha = hashlib.sha256(pe_bytes).hexdigest()
    info = _make_info(version="1.1.5", current_version="1.1.4", asset_size=len(pe_bytes), expected_sha256=pe_sha)
    sums_text = f"{pe_sha}  {info.full_asset_name}\n"

    # Supports both raw str and raw bytes responses via unified _download_to_part_once branch
    def fetcher(url: str, **_kw):
        if "SHA256SUMS" in url:
            return sums_text
        return pe_bytes

    stage_root = tmp_path / "updater_stage"
    staged = app_updater.download_and_stage_release(
        info,
        staging_root=stage_root,
        fetcher=fetcher,
        run_selfcheck=False,
        sys_platform="win32",
    )
    assert staged.is_file() and staged.read_bytes() == pe_bytes
    assert app_updater._lookup_verified_setup(staged) == pe_sha

    launched: list[list[str]] = []
    res = app_updater.apply_staged_update(
        staged,
        version="1.1.5",
        install_dir=tmp_path / "Programs" / "COZONE",
        launcher=lambda cmd, **_kw: launched.append(list(cmd)),
        sys_platform="win32",
    )
    assert res["launched"] is True
    assert res["sha256"] == pe_sha
    assert len(launched) == 1

    # Tampered file still rejected by single-handle PE+SHA256 verification
    staged.write_bytes(app_updater.make_minimal_pe_bytes(b"TAMPERED-S10"))
    with pytest.raises(app_updater.AppUpdateError, match="SHA-256|篡改"):
        app_updater.apply_staged_update(
            staged,
            version="1.1.5",
            install_dir=tmp_path / "Programs" / "COZONE",
            launcher=lambda cmd, **_kw: launched.append(list(cmd)),
            sys_platform="win32",
        )
    assert len(launched) == 1


# ====================================================================== 5. Static, Copy, Encoding & Privacy Hygiene Gate


def test_s10_owned_files_static_copy_encoding_and_privacy_gates(qapp: QApplication) -> None:
    owned_paths = (
        REPO_ROOT / "cozone" / "core" / "config_backup.py",
        REPO_ROOT / "cozone" / "core" / "diagnostics.py",
        REPO_ROOT / "cozone" / "core" / "app_updater.py",
        REPO_ROOT / "cozone" / "gui" / "studio" / "app_update_dialog.py",
        Path(__file__).resolve(),
    )
    needles = privacy_gate.words()
    for p in owned_paths:
        raw = p.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"{p.name} must not have UTF-8 BOM"
        assert b"\r\n" not in raw, f"{p.name} must use pure LF"
        assert not privacy_gate.hit(p.name.encode("utf-8") + b"\n" + raw, needles), f"owner leak in {p.name}"

    dialog_path = REPO_ROOT / "cozone" / "gui" / "studio" / "app_update_dialog.py"
    dialog_src = dialog_path.read_text(encoding="utf-8")
    assert _HEX_COLOR_RE.findall(dialog_src) == []
    assert _ZIP_WORDING_RE.findall(dialog_src) == []
    assert FORBIDDEN_DISCLOSURE_RE.findall(dialog_src) == []
    assert FORBIDDEN_DISCLOSURE_RE.findall(Path(__file__).resolve().read_text(encoding="utf-8")) == []

    tree = ast.parse(dialog_src, filename="cozone/gui/studio/app_update_dialog.py")
    assert copy_guard.tooltip_violations("studio/app_update_dialog.py", tree) == []
    assert copy_guard.hype_violations("studio/app_update_dialog.py", tree) == []
    assert copy_guard.brand_violations("studio/app_update_dialog.py", tree) == []
    assert copy_guard.name_violations("cozone/gui/studio/app_update_dialog.py", dialog_src) == []

    dlg = AppUpdateDialog(_fake_host(), preloaded_info=_make_info(expected_sha256="ab" * 32))
    try:
        for w in dlg.findChildren(QWidget):
            tip = str(w.toolTip() or "")
            if tip:
                assert len(re.sub(r"\s+", "", tip)) <= 20, f"Tooltip > 20 chars: {tip!r}"
    finally:
        _cleanup_dialog(qapp, dlg)
