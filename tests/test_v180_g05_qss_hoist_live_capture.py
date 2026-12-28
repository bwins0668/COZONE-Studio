"""COZONE Studio v1.8.0 G05 regression suite:
- Alabaster subtle token (#615c55) >= 4.55:1 WCAG AA contrast across all 5 surfaces.
- Global QSS hoist into studio_theme.build_stylesheet() / build_studio_qss() for #musicDl*,
  QWidget#studioTransfersPage, and static #studioLive* stage rules.
- MusicHubPage & TransfersPage drop local widget styleSheet() to 0 chars when global ogStudio
  stylesheet is active while preserving standalone fallback QSS, _applied_theme_sig caching
  (without devicePixelRatioF on MusicHubPage), and TransfersPage >= 30 WCAG contrast pairs.
- LiveHubPage _applied_stage_theme_sig short-circuit, global QSS reuse, and explicit
  self._health_store.close() inside shutdown() flushing pending probe state & stopping _flush_timer.
- CapturePage lightweight cozone.core.netdisk_pwd import (zero cozone.engines import on load/paste),
  post-destruction shiboken6/is_qt_valid guards & self Qt receiver binding for _on_qr_files_decoded
  and _on_submit_dups_done, and strictly zero hardcoded #RRGGBB hex color literals.
"""
from __future__ import annotations

import ast
import inspect
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent, QObject, Signal
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QApplication

from cozone.core import archive_extract as AE
from cozone.core import settings as S
from cozone.core.live_health import LiveHealth, LiveHealthStatus, LiveHealthStore
from cozone.gui import qthreads
from cozone.gui.studio import page_capture as PC
from cozone.gui.studio import page_live as PL
from cozone.gui.studio import page_music as PM
from cozone.gui.studio import page_transfers as PT
from cozone.gui.studio.page_capture import CapturePage
from cozone.gui.studio.page_live import LiveHubPage
from cozone.gui.studio.page_music import MusicHubPage
from cozone.gui.studio.page_transfers import TransfersPage
from cozone.gui.studio.theme import (
    ACCENT_PRESETS,
    DENSITY_METRICS,
    STUDIO_THEMES,
    TOKENS,
    build_studio_qss,
    build_stylesheet,
    studio_theme,
    wcag_contrast_ratio,
)
from cozone.gui.studio.window import StudioWindow
from tests import qt_helpers
from tests.test_v091_copy_guard import tooltip_violations
from tools import privacy_gate

ROOT = Path(__file__).resolve().parents[1]
ZERO_HEX_PAGES = (
    ROOT / "cozone" / "gui" / "studio" / "page_music.py",
    ROOT / "cozone" / "gui" / "studio" / "page_transfers.py",
    ROOT / "cozone" / "gui" / "studio" / "page_capture.py",
)
OWNED_FILES = (
    ROOT / "cozone" / "gui" / "studio" / "theme.py",
    *ZERO_HEX_PAGES,
    ROOT / "cozone" / "gui" / "studio" / "page_live.py",
    Path(__file__).resolve(),
)
_HEX_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b")


@pytest.fixture(scope="module")
def qapp(request) -> QApplication:
    return qt_helpers.qapp(request)


def _flush(app: QApplication, ticks: int = 6) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    for _ in range(ticks):
        app.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


class _StubHost(QObject):
    tasks_updated = Signal()
    status_changed = Signal()
    bulk_changed = Signal()
    toast_requested = Signal(str)

    def __init__(self, tmp_path: Path) -> None:
        super().__init__()
        out_dir = tmp_path / "out"
        out_dir.mkdir(parents=True, exist_ok=True)
        self.s = S.Settings(out_dir=str(out_dir))
        self.s.watch_clipboard = False
        self.toasts: list[str] = []
        self.toast_requested.connect(self.toasts.append)
        self._paused_plats: dict[str, str] = {}
        self.sched = SimpleNamespace(
            tasks={},
            order=[],
            paused=False,
            paused_platforms=lambda: dict(self._paused_plats),
            total_speed=lambda: 0.0,
            bulk_batches=lambda: [],
        )

    def analyse_text(self, raw: str) -> dict:
        urls = [ln.strip() for ln in raw.splitlines() if ln.strip().startswith(("http://", "https://"))]
        cands = [SimpleNamespace(url=u, raw_url=u, platform="sites", kind="single") for u in urls]
        return {
            "count": len(cands),
            "platforms": ["sites"] if cands else [],
            "candidates": cands,
            "needs_netdisk_code": False,
        }

    def admit_text_detailed(self, raw: str, **_kw) -> dict:
        del raw
        return {"added": 1, "duplicates": 0, "failed": 0, "errors": [], "receipts": []}

    def mark_tasks_dirty(self) -> None:
        return None


# ---------------------------------------------------------------------------
# 0. Static Hygiene: Zero Hex Literals, LF/No-BOM, Tooltips & Privacy Gate
# ---------------------------------------------------------------------------


def test_v180_g05_static_hygiene_zero_hex_and_privacy_gate() -> None:
    needles = privacy_gate.words()
    for path in OWNED_FILES:
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM found in {path.name}"
        assert b"\r" not in raw, f"CRLF found in {path.name}"
        if needles:
            assert not privacy_gate.hit(path.name.encode("utf-8") + b"\n" + raw, needles), (
                f"privacy_gate hit in {path.name}"
            )

    for path in ZERO_HEX_PAGES:
        text = path.read_text(encoding="utf-8")
        assert _HEX_RE.findall(text) == [], f"Hex color literal in {path.name}: {_HEX_RE.findall(text)}"
        viols = tooltip_violations(path, ast.parse(text, filename=path.name))
        assert viols == [], f"Tooltip > 20 chars in {path.name}: {viols}"

    # MusicHubPage._apply_theme must not inspect devicePixelRatioF()
    apply_src = inspect.getsource(MusicHubPage._apply_theme)
    assert "devicePixelRatioF" not in apply_src

    # CapturePage AST must contain zero cozone.engines / ...engines imports
    cap_tree = ast.parse((ROOT / "cozone" / "gui" / "studio" / "page_capture.py").read_text(encoding="utf-8"))
    engine_imports: list[str] = []
    for node in ast.walk(cap_tree):
        if isinstance(node, ast.ImportFrom) and node.module and "engines" in node.module:
            engine_imports.append(f"line {node.lineno}: from {node.module}")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if "engines" in alias.name:
                    engine_imports.append(f"line {node.lineno}: import {alias.name}")
    assert engine_imports == [], f"Forbidden engines import(s) in page_capture.py: {engine_imports}"


# ---------------------------------------------------------------------------
# 1. Alabaster Subtle WCAG AA (>= 4.55:1) & Cached Global QSS Hoisting
# ---------------------------------------------------------------------------


def test_alabaster_subtle_contrast_and_hoisted_global_stylesheet() -> None:
    alb = TOKENS["alabaster"]
    assert alb["subtle"].lower() == TOKENS["alabaster"]["subtle"].lower()
    assert int(alb["subtle"][1:], 16) == 0x615C55

    five_surfaces = ("bg", "surface", "card", "card2", "input")
    for surf_key in five_surfaces:
        ratio = wcag_contrast_ratio(alb["subtle"], alb[surf_key])
        assert ratio >= 4.55, f"alabaster subtle on {surf_key} ({alb[surf_key]}): {ratio:.4f} < 4.55"

    for extra_key in ("hover", "sel"):
        assert wcag_contrast_ratio(alb["subtle"], alb[extra_key]) >= 4.5

    allowed_radii = {0, 2, 4, 6, 8, 12, 13, 17, 19}
    required_hoisted_selectors = (
        "QMainWindow#ogStudio",
        "QWidget#musicDownloaderPage",
        "QFrame#musicDlSearchCard",
        "QFrame#musicDlTrackRow",
        "QProgressBar#musicDlQueueProgress",
        "QWidget#studioTransfersPage",
        'QWidget#studioTransfersPage QPushButton[tier="primary"]',
        'QWidget#studioTransfersPage QPushButton[pill="true"]',
        "#studioLiveEpgPanel",
        "#studioLiveStageCtrlBar",
        "#studioLiveStageVolSlider::groove:horizontal",
        "#studioLiveStageRecallPill",
        '#studioLiveFailoverBanner[state="err"]',
        "#studioLiveRecentPill",
        'QPushButton[liveRecentChip="true"]',
        "#studioLiveModeBar",
        'QPushButton[liveCatChip="true"]',
    )

    for th in STUDIO_THEMES:
        for acc in ACCENT_PRESETS:
            for den in DENSITY_METRICS:
                q1 = studio_theme.build_stylesheet(th, accent_key=acc, density=den, scale_pct=100)
                q2 = build_studio_qss(th, accent_key=acc, density=den, scale_pct=100)
                q3 = build_stylesheet(th, accent_key=acc, density=den, scale_pct=100)
                assert q1 is q2 and q2 is q3, "build_stylesheet must hit _COMPILED_QSS_CACHE identity"
                for sel in required_hoisted_selectors:
                    assert sel in q1, f"Missing hoisted selector {sel!r} in {th}/{acc}/{den}"
                radii = {int(m.group(1)) for m in re.finditer(r"border-radius:\s*(\d+)px", q1)}
                assert not (radii - allowed_radii), f"Off-grid radii in {th}: {sorted(radii - allowed_radii)}"


# ---------------------------------------------------------------------------
# 2. MusicHubPage & TransfersPage: 0 Local QSS Chars with Global QSS + Fallback
# ---------------------------------------------------------------------------


def test_music_and_transfers_zero_local_qss_under_global_ogstudio_and_standalone_fallback(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app_root = tmp_path / "app_cfg"
    app_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(PM, "_cozone_app_dir", lambda: app_root)
    monkeypatch.setattr(S, "app_dir", lambda: app_root)

    host = _StubHost(tmp_path)
    prev_pref = studio_theme.preference
    music_page: MusicHubPage | None = None
    xfer_page: TransfersPage | None = None
    music_page2: MusicHubPage | None = None
    xfer_page2: TransfersPage | None = None
    try:
        # Phase A: Standalone without global ogStudio stylesheet -> fallback local QSS applied
        qapp.setStyleSheet("")
        studio_theme._last_applied_qss = ""
        studio_theme._last_qss_signature = None

        music_page = MusicHubPage(host)
        xfer_page = TransfersPage(host)
        assert len(music_page.styleSheet()) > 0
        assert "QFrame#musicDlSearchCard" in music_page.styleSheet()
        assert len(xfer_page.styleSheet()) > 0
        assert "QWidget#studioTransfersPage" in xfer_page.styleSheet()
        standalone_pairs = xfer_page.theme_contrast_pairs()
        assert len(standalone_pairs) >= 30
        assert all(PT._wcag_contrast_ratio(fg, bg) >= 4.5 for _name, fg, bg in standalone_pairs)

        # Phase B: Activate global ogStudio stylesheet -> local QSS drops to 0 chars!
        studio_theme.apply("obsidian", app=qapp, accent="cobalt", density="comfortable", scale=100)
        _flush(qapp)
        assert "QMainWindow#ogStudio" in qapp.styleSheet()
        assert music_page.styleSheet() == "" and len(music_page.styleSheet()) == 0
        assert xfer_page.styleSheet() == "" and len(xfer_page.styleSheet()) == 0

        # Freshly constructed pages under active global QSS also keep 0 local QSS chars
        music_page2 = MusicHubPage(host)
        xfer_page2 = TransfersPage(host)
        assert len(music_page2.styleSheet()) == 0
        assert len(xfer_page2.styleSheet()) == 0
        obs_pairs = xfer_page2.theme_contrast_pairs()
        assert len(obs_pairs) >= 30
        assert all(PT._wcag_contrast_ratio(fg, bg) >= 4.5 for _name, fg, bg in obs_pairs)

        # Verify _applied_theme_sig short-circuit idempotency (zero setStyleSheet calls)
        ss_calls: list[str] = []
        monkeypatch.setattr(music_page2, "setStyleSheet", lambda s: ss_calls.append(f"music:{len(s)}"))
        monkeypatch.setattr(xfer_page2, "setStyleSheet", lambda s: ss_calls.append(f"xfer:{len(s)}"))
        music_page2._apply_theme()
        music_page2._apply_theme()
        xfer_page2.apply_theme()
        xfer_page2.apply_theme()
        assert ss_calls == []
        assert xfer_page2.theme_contrast_pairs() == obs_pairs

        # Hot-switch to alabaster -> still 0 local QSS chars, contrast pairs updated for alabaster
        studio_theme.apply("alabaster", app=qapp, accent="cobalt", density="comfortable", scale=100)
        _flush(qapp)
        assert len(music_page.styleSheet()) == 0
        assert len(xfer_page.styleSheet()) == 0
        assert len(music_page2.styleSheet()) == 0
        assert len(xfer_page2.styleSheet()) == 0
        alb_pairs = xfer_page2.theme_contrast_pairs()
        assert len(alb_pairs) >= 30
        assert alb_pairs != obs_pairs
        for role_name, fg_hex, bg_hex in alb_pairs:
            ratio = PT._wcag_contrast_ratio(fg_hex, bg_hex)
            assert ratio >= 4.5, f"[alabaster] {role_name}: {fg_hex} on {bg_hex} = {ratio:.2f} < 4.5"
    finally:
        for pg in (music_page, xfer_page, music_page2, xfer_page2):
            if pg is not None:
                pg.shutdown()
                pg.deleteLater()
        studio_theme.apply(prev_pref, app=qapp)
        _flush(qapp)

    # Phase C: Real StudioWindow mounts MusicHubPage & TransfersPage with 0 local QSS chars
    s_win = S.Settings(out_dir=str(tmp_path / "win_dl"))
    s_win.theme = "obsidian"
    s_win.studio_accent = "cobalt"
    s_win.check_updates = False
    s_win.auto_update_kernel = False
    s_win.watch_clipboard = False
    s_win.minimize_to_tray = False
    s_win.restore_tasks = False
    win = StudioWindow(s_win)
    try:
        if win.page_cinema is not None:
            win.page_cinema._init_load_timer.stop()
        win._ensure_music_page()
        win.switch_page("transfers")
        _flush(qapp)
        assert win.page_music is not None
        assert win.page_transfers is not None
        for th in STUDIO_THEMES:
            studio_theme.apply(th, app=qapp)
            _flush(qapp)
            assert win.page_music.styleSheet() == ""
            assert win.page_transfers.styleSheet() == ""
            assert len(win.page_transfers.theme_contrast_pairs()) >= 30
    finally:
        win.shutdown()
        win.close()
        win.deleteLater()
        studio_theme.apply(prev_pref, app=qapp)
        _flush(qapp)


# ---------------------------------------------------------------------------
# 3. LiveHubPage: Stage Global QSS Reuse + shutdown() Closes LiveHealthStore
# ---------------------------------------------------------------------------


def test_live_hub_stage_qss_hoist_and_shutdown_closes_health_store(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prev_pref = studio_theme.preference
    studio_theme.apply("obsidian", app=qapp)
    _flush(qapp)

    health_path = tmp_path / "live-health.json"
    prefs_path = tmp_path / "live-prefs.json"
    custom_sources_path = tmp_path / "live-sources.json"
    store = LiveHealthStore(path=health_path, flush_delay_sec=60.0)
    # Schedule a delayed dirty probe write so _flush_timer is actively running
    now = time.time()
    store.update(
        LiveHealth(
            key="cctv1_hd",
            status=LiveHealthStatus.VERIFIED,
            checked_at=now,
            expires_at=now + 900.0,
            latency_ms=88,
            tested_at=now,
        )
    )
    assert store._flush_timer is not None
    assert store._dirty is True
    assert not health_path.exists()

    host = _StubHost(tmp_path)
    epg_stub = SimpleNamespace(
        now_next=lambda *_a, **_kw: None,
        ensure_loaded_async=lambda *_a, **_kw: None,
        shutdown=lambda: None,
    )
    page = LiveHubPage(
        host,
        health_store=store,
        epg_service=epg_stub,
        prefs_path=prefs_path,
        auto_probe=False,
        custom_source_store=PL.LiveCustomSourceStore(custom_sources_path),
    )
    try:
        assert "QMainWindow#ogStudio" in qapp.styleSheet()
        stage_widgets = (
            page.epg_panel,
            page.stage_ctrl_bar,
            page.channel_detail_card,
            page._policy_panel,
            page.failover_banner,
            page.recent_filter_pill,
            page.favorite_filter_pill,
            page.recent_strip_wrap,
            page._catalog_mode_bar,
        )
        for w in stage_widgets:
            assert w.styleSheet() == "", f"{w.objectName()} should reuse global QSS, got {w.styleSheet()!r}"

        # Short-circuit check on _apply_stage_theme_styles
        sig1 = page._applied_stage_theme_sig
        assert sig1 is not None
        overlay_calls: list[int] = []
        orig_overlay = page._apply_overlay_theme_styles
        monkeypatch.setattr(page, "_apply_overlay_theme_styles", lambda: (overlay_calls.append(1), orig_overlay())[1])
        page._apply_stage_theme_styles()
        assert overlay_calls == [], "_applied_stage_theme_sig must short-circuit redundant stage restyles"

        # Failover banner dynamic state transition stays 0 local QSS chars under global stylesheet
        page._show_failover_banner("全部线路均不可用", all_failed=True)
        assert page.failover_banner.property("state") == "err"
        assert page.failover_banner.styleSheet() == ""
        page._hide_failover_banner()

        # Standalone fallback check when global QSS is cleared
        qapp.setStyleSheet("")
        page._apply_stage_theme_styles()
        assert "#studioLiveStageCtrlBar" in page.stage_ctrl_bar.styleSheet()

        # Restore global QSS -> local stage QSS cleared back to 0 chars
        studio_theme.apply("alabaster", app=qapp)
        _flush(qapp)
        for w in stage_widgets:
            assert w.styleSheet() == ""

        # shutdown() MUST explicitly close self._health_store, cancelling _flush_timer & flushing disk state
        page.shutdown()
        assert store._closed is True
        assert store._flush_timer is None
        assert store._dirty is False
        assert health_path.is_file()
        persisted = json.loads(health_path.read_text(encoding="utf-8"))
        assert "cctv1_hd" in json.dumps(persisted)

        reloaded = LiveHealthStore(path=health_path, flush_delay_sec=0.0)
        try:
            rec = reloaded.get("cctv1_hd")
            assert rec.status == LiveHealthStatus.VERIFIED
            assert rec.latency_ms == 88
        finally:
            reloaded.close()
    finally:
        page.shutdown()
        page.deleteLater()
        store.close()
        studio_theme.apply(prev_pref, app=qapp)
        _flush(qapp)


# ---------------------------------------------------------------------------
# 4. CapturePage: Zero cozone.engines Load & Post-Destruction Callback Safety
# ---------------------------------------------------------------------------


def test_capture_page_zero_engines_import_on_load_and_smart_paste(tmp_path: Path) -> None:
    sb = tmp_path / "sb_subproc"
    for sub in ("a", "l", "h", "t"):
        (sb / sub).mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env.update(
        {
            "APPDATA": str(sb / "a"),
            "LOCALAPPDATA": str(sb / "l"),
            "USERPROFILE": str(sb / "h"),
            "HOME": str(sb / "h"),
            "TEMP": str(sb / "t"),
            "TMP": str(sb / "t"),
            "COZONE_DATA_DIR": str(sb / "a" / "COZONE"),
            "OMNIGRAB_DATA_DIR": str(sb / "a" / "OmniGrab"),
            "QT_QPA_PLATFORM": "offscreen",
            "PYTHONPATH": str(ROOT),
        }
    )
    probe_code = (
        "import json, sys\n"
        "import cozone.gui.studio.page_capture as pc\n"
        "after_import = [k for k in sys.modules if k == 'cozone.engines' or k.startswith('cozone.engines.')]\n"
        "p_txt = pc.text_pwd('链接如下 提取码: xy12')\n"
        "p_url = pc.pwd_from_query('https://pan.baidu.com/s/1AbCdEfG?pwd=ab34')\n"
        "formatted = pc.format_smart_paste_links([('https://pan.baidu.com/s/1AbCdEfG', 'xy12')])\n"
        "line = pc.ParsedBatchUrl('https://pan.baidu.com/s/1AbCdEfG', 'xy12').to_paste_line()\n"
        "after_helpers = [k for k in sys.modules if k == 'cozone.engines' or k.startswith('cozone.engines.')]\n"
        "print(json.dumps({'after_import': after_import, 'after_helpers': after_helpers, "
        "'p_txt': p_txt, 'p_url': p_url, 'formatted': formatted, 'line': line}))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe_code],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    data = json.loads(proc.stdout.strip().splitlines()[-1])
    assert data["after_import"] == [], f"page_capture eagerly imported engines: {data['after_import']}"
    assert data["after_helpers"] == [], f"netdisk_pwd helpers imported engines: {data['after_helpers']}"
    assert data["p_txt"] == "xy12"
    assert data["p_url"] == "ab34"
    assert "xy12" in data["formatted"]
    assert "xy12" in data["line"]


def test_capture_page_post_destruction_qr_and_submit_dup_callback_safety(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = _StubHost(tmp_path)
    qr_gate = threading.Event()
    dup_gate = threading.Event()
    qr_started = threading.Event()
    dup_started = threading.Event()

    def _delayed_qr_extract(_paths):
        qr_started.set()
        qr_gate.wait(timeout=2.0)
        return ("https://pan.quark.cn/s/postDestroyQr",)

    def _delayed_find_dups(folder: str, _names):
        dup_started.set()
        dup_gate.wait(timeout=2.0)
        return [Path(folder) / "existing_video.mp4"]

    monkeypatch.setattr(PC, "extract_qr_payloads_from_files", _delayed_qr_extract)
    monkeypatch.setattr(AE, "find_local_duplicates", _delayed_find_dups)

    img = QImage(24, 24, QImage.Format.Format_ARGB32)
    img.fill(QColor(255, 255, 255))
    png_path = tmp_path / "drop_qr.png"
    assert img.save(str(png_path), "PNG")

    page = CapturePage(host)
    page.handle_dropped_files([str(png_path)])
    assert qr_started.wait(timeout=2.0)

    page.link_edit.setPlainText("https://cdn.example.org/existing_video.mp4")
    page.submit_capture()
    assert dup_started.wait(timeout=2.0)

    # Clear initial submit toast, then destroy CapturePage BEFORE workers finish
    host.toasts.clear()
    dead_ref = page
    page.deleteLater()
    _flush(qapp, 8)
    assert shiboken6.isValid(dead_ref) is False

    # Unblock background workers; Qt receiver context `self` + entry guards must prevent C++ access crashes
    qr_gate.set()
    dup_gate.set()
    assert qthreads.wait_orphans(3000)
    _flush(qapp, 8)

    # Direct invocation on the destroyed wrapper must also short-circuit cleanly with zero RuntimeError
    CapturePage._on_qr_files_decoded(dead_ref, None, 1, ("https://pan.quark.cn/s/directDead1",), None)
    CapturePage._on_qr_image_decoded(dead_ref, None, ("https://pan.quark.cn/s/directDead2",), None)
    CapturePage._on_submit_dups_done(dead_ref, None, [Path(host.s.out_dir) / "existing_video.mp4"], None)
    assert host.toasts == []
