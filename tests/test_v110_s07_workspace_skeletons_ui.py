"""COZONE v1.1.0 S07 regression suite:
- Non-blocking ShimmerSkeleton loading states across Capture, Sniff, Subscriptions, and Library workspaces
- Zero hardcoded hex literals in page_sniff.py and page_subscriptions.py + 4-theme WCAG >= 4.5:1 contrast
- Subscriptions batch refresh smooth progress ("正在检查 X/Y 个订阅…") and first-load shimmer skeleton
- Library 1,200-item <16ms showEvent, deferred off-screen thumbnail requests, frame-batched dataChanged,
  Windows CREATE_NO_WINDOW (0x08000000) subprocess flag injection, and tightened failure observability
- Zero orphan top-level popup widgets across rapid workspace/page switches + visual verification PNGs
"""
from __future__ import annotations

import ast
import os
from pathlib import Path
import re
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QObject, Qt, Signal
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QApplication, QLabel, QWidget

from cozone.core import durable, relocate, settings as S, trash
from cozone.core.library import Library, library_file
from cozone.core.media_discovery import MediaCandidate
from cozone.core.search_history_store import SearchHistoryStore
from cozone.core import search_history_store as hist_mod
from cozone.core.subscriptions import SubscriptionStore
import cozone.gui.studio.library_model as lib_model_mod
from cozone.gui.studio.library_model import (
    StudioLibraryDelegate,
    StudioLibraryModel,
    WINDOWS_CREATE_NO_WINDOW,
    _reveal_file_or_folder,
    _subprocess_creationflags,
    contrast_ratio,
    extract_video_thumbnail_ffmpeg,
    probe_video_duration_ffprobe,
)
from cozone.gui.studio.motion import LoadingPulseBar, ShimmerSkeleton
import cozone.gui.studio.page_cinema as page_cinema_mod
import cozone.gui.studio.page_live as page_live_mod
from cozone.gui.studio.page_capture import CapturePage
from cozone.gui.studio.page_library import LibraryGridSkeleton, LibraryPage
from cozone.gui.studio.page_sniff import SniffStudioPage, _contrast_ratio
from cozone.gui.studio.page_subscriptions import SubscriptionsPage, ensure_wcag_contrast, wcag_contrast_ratio
from cozone.gui.studio.theme import STUDIO_THEMES, TOKENS, studio_theme
from cozone.gui.studio.window import StudioWindow
from cozone.gui.thumbs import ThumbLoader
from tests import qt_helpers

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SCREEN_DIR = Path(r"D:\cozone-build\verify-110\screens")


@pytest.fixture(scope="module")
def qapp(request) -> QApplication:
    return qt_helpers.qapp(request)


def _flush(app: QApplication, rounds: int = 5) -> None:
    for _ in range(rounds):
        app.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        app.processEvents()


def _wait_until(app: QApplication, pred, timeout_s: float = 4.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        _flush(app, 2)
        if pred():
            return
        time.sleep(0.01)
    _flush(app, 4)
    assert pred()


def _screen_output_dir(tmp_path: Path) -> Path:
    override = os.environ.get("S07_SCREEN_DIR", "").strip()
    if override:
        out = Path(override)
    elif Path("D:/").exists():
        out = DEFAULT_SCREEN_DIR
    else:
        out = tmp_path / "screens"
    out.mkdir(parents=True, exist_ok=True)
    return out


@pytest.fixture(autouse=True)
def _isolated_sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "s07_profile"
    for key in ("APPDATA", "LOCALAPPDATA", "USERPROFILE", "HOME", "TEMP", "TMP"):
        sub = root / key.lower()
        sub.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv(key, str(sub))
    app_root = root / "appdata" / "COZONE"
    app_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    monkeypatch.setenv("OG_SKIP_ONBOARDING", "1")
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")
    monkeypatch.setenv("COZONE_NO_DESKTOP_SHORTCUT", "1")
    monkeypatch.setattr(S, "app_dir", lambda: app_root)
    monkeypatch.setattr(hist_mod, "_SHARED_STORE", SearchHistoryStore(base_dir=app_root))
    monkeypatch.setattr(page_cinema_mod, "fetch_playable_catalog_page", lambda *_a, **_k: ([], [], 0))
    monkeypatch.setattr(page_live_mod, "probe_channels", lambda *_a, **_k: ())
    return app_root


# ---------------------------------------------------------------------------
# 1. Static Hex, Encoding & AST Hygiene Audit across S07 Target Files
# ---------------------------------------------------------------------------


def test_s07_zero_hardcoded_hex_and_pure_utf8_lf_encoding() -> None:
    hex_re = re.compile(r"#[0-9a-fA-F]{3,8}\b")
    zero_hex_targets = (
        "cozone/gui/studio/page_capture.py",
        "cozone/gui/studio/page_sniff.py",
        "cozone/gui/studio/page_subscriptions.py",
        "cozone/gui/studio/page_library.py",
        "cozone/gui/studio/library_model.py",
    )
    for rel in zero_hex_targets:
        path = REPO_ROOT / rel
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM forbidden in {rel}"
        assert b"\r" not in raw, f"CRLF forbidden in {rel}"
        text = raw.decode("utf-8")
        hits = hex_re.findall(text)
        assert not hits, f"Hardcoded hex literals found in {rel}: {hits}"
        tree = ast.parse(text, filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                assert not hex_re.search(node.value), f"{rel}:L{node.lineno} hardcoded hex {node.value!r}"


# ---------------------------------------------------------------------------
# 2. CapturePage: Compact ShimmerSkeleton, Cancel Button & Generation Guard
# ---------------------------------------------------------------------------


def test_s07_capture_probe_skeleton_cancel_and_generation_drop(qapp: QApplication, tmp_path: Path) -> None:
    gate1 = threading.Event()
    started1 = threading.Event()
    gate2 = threading.Event()
    started2 = threading.Event()

    def _controlled_probe(target: str, stop=None, **_kw):
        if "FirstShare" in target:
            started1.set()
            gate1.wait(timeout=3.0)
            return SimpleNamespace(
                badge_text="旧链接结果",
                badge_tone="err",
                dead_alert=True,
                quota_warning="",
                detail_line="STALE_RESULT_MUST_BE_DROPPED",
                is_netdisk=True,
                platform="baidu",
                resolved_url=target,
                access_code="old1",
            )
        started2.set()
        gate2.wait(timeout=3.0)
        if callable(stop) and stop():
            return None
        return SimpleNamespace(
            badge_text="有效分享 · 1.2 GB",
            badge_tone="ok",
            dead_alert=False,
            quota_warning="",
            detail_line="探测通过：含 3 个媒体文件",
            is_netdisk=True,
            platform="quark",
            resolved_url=target,
            access_code="qk88",
        )

    opts = S.Settings(out_dir=str(tmp_path / "dl"), auto_update_kernel=False, check_updates=False)
    from cozone.gui.studio.engine_host import StudioHost

    host = StudioHost(opts)
    page = CapturePage(host, probe_fn=_controlled_probe)
    try:
        page.resize(1120, 720)
        page.show()
        _flush(qapp)

        assert isinstance(page.probe_skeleton, ShimmerSkeleton)
        assert page.probe_loading_row.isHidden()

        # Start probe #1 -> shimmer skeleton + cancel button visible immediately
        page.link_edit.setPlainText("https://pan.baidu.com/s/1FirstShare001")
        page._refresh_analysis()
        gen1 = page.start_intent_probe_now()
        assert started1.wait(timeout=2.0)
        _flush(qapp)
        assert page.is_probing is True
        assert page.probe_loading_row.isVisible()
        assert page.probe_skeleton.isVisible()
        assert page.cancel_probe_btn.isVisible()

        # Paste new link #2 while #1 is still in flight -> generation advances & stale #1 is discarded
        page.link_edit.setPlainText("https://pan.quark.cn/s/SecondShare002")
        _flush(qapp)
        assert page._probe_gen > gen1
        page._refresh_analysis()
        gen2 = page.start_intent_probe_now()
        assert gen2 > gen1
        assert started2.wait(timeout=2.0)

        # Unblock stale #1 late -> MUST NOT overwrite #2's active skeleton or text
        gate1.set()
        _flush(qapp, 6)
        assert "STALE_RESULT" not in page.probe_detail_lbl.text()
        assert page.recog_badge.text() != "旧链接结果"
        assert page.probe_loading_row.isVisible()

        # Let #2 finish -> skeleton hides cleanly and fresh metadata renders
        gate2.set()
        _wait_until(qapp, lambda: not page.is_probing and "探测通过" in page.probe_detail_lbl.text())
        assert page.probe_loading_row.isHidden()
        assert page.pwd_edit.text() == "qk88"

        # Start another probe and test user cancel button + page hide generation invalidation
        gate1.clear()
        started1.clear()
        page.link_edit.setPlainText("https://pan.baidu.com/s/1FirstShareCancel")
        page._refresh_analysis()
        gen3 = page.start_intent_probe_now()
        assert started1.wait(timeout=2.0)
        assert page.probe_loading_row.isVisible()

        page.cancel_probe_btn.click()
        _flush(qapp)
        assert page._probe_gen > gen3
        assert page.is_probing is False
        assert page.probe_loading_row.isHidden()
        assert "已取消" in page.probe_detail_lbl.text()
        gate1.set()
        _flush(qapp, 4)
        assert "STALE_RESULT" not in page.probe_detail_lbl.text()

        # Page hide (tab switch) also bumps generation and hides loading skeleton
        gate1.clear()
        started1.clear()
        page.link_edit.setPlainText("https://pan.baidu.com/s/1FirstShareHide")
        page._refresh_analysis()
        gen4 = page.start_intent_probe_now()
        assert started1.wait(timeout=2.0)
        page.hide()
        _flush(qapp)
        assert page._probe_gen > gen4
        assert page.is_probing is False
        gate1.set()
        _flush(qapp, 4)
        assert "STALE_RESULT" not in page.probe_detail_lbl.text()
    finally:
        gate1.set()
        gate2.set()
        page.shutdown()
        page.close()
        page.deleteLater()
        host.shutdown()
        _flush(qapp)


# ---------------------------------------------------------------------------
# 3. SniffStudioPage: Streaming Loading Bar + Shimmer Rows + 4-Theme Contrast + Paper Shot
# ---------------------------------------------------------------------------


def test_s07_sniff_streaming_skeleton_4_theme_contrast_and_paper_shot(
    qapp: QApplication, tmp_path: Path
) -> None:
    opts = S.Settings(out_dir=str(tmp_path / "dl"), auto_update_kernel=False, check_updates=False, motion_mode="reduced")
    from cozone.gui.studio.engine_host import StudioHost

    host = StudioHost(opts)
    page = SniffStudioPage(host)
    screens = _screen_output_dir(tmp_path)
    prev_theme = studio_theme.name
    try:
        page.resize(1180, 760)
        page.show()
        page.ensure_initialized()
        _flush(qapp)

        assert isinstance(page.loading_skeleton, ShimmerSkeleton)
        assert isinstance(page.loading_pulse, LoadingPulseBar)
        assert page.loading_banner.isHidden()
        assert page._embedded is not None

        # Deep sniff probing before candidates arrive -> top streaming pulse + shimmer placeholder rows
        page._embedded.controller.busy_changed.emit(True)
        page._embedded.controller.status_changed.emit("正在深度嗅探网页 HLS 清单与音视频流…")
        _flush(qapp)
        assert page.is_sniff_loading is True
        assert page.loading_pulse.isVisible()
        assert page.loading_banner.isVisible()
        assert "HLS" in page.loading_status_lbl.text()
        assert page._embedded.result_stack.currentWidget() is page.loading_skeleton
        assert page.loading_skeleton.isVisible()

        # Capture required Warm Paper screenshot during active sniff streaming/skeleton state
        studio_theme.apply("paper", app=qapp, reduced_motion=True)
        _flush(qapp, 4)
        sniff_png = screens / "S07_sniff_paper.png"
        assert page.grab().save(str(sniff_png), "PNG")
        assert sniff_png.is_file() and sniff_png.stat().st_size > 2048

        # Stream in diverse candidates (including warn/err roles) while probing continues
        cands = (
            MediaCandidate(url="https://cdn.example.test/main_1080.mp4", kind="video", title="主视频 1080p", height=1080, width=1920, size_bytes=48_000_000),
            MediaCandidate(url="https://cdn.example.test/cover.jpg", kind="image", title="封面海报", height=1080, width=1920, size_bytes=620_000),
            MediaCandidate(url="https://cdn.example.test/bgm.flac", kind="audio", title="伴奏音轨", size_bytes=12_000_000),
            MediaCandidate(url="https://cdn.example.test/live.m3u8", kind="hls", title="直播流", live=True),
            MediaCandidate(url="https://v.qq.com/x/page/a0012345678.html", kind="video", title="平台内嵌流", requires_resolution=True),
        )
        page._embedded.model.set_candidates(cands)
        page._embedded._refresh_results()
        _flush(qapp)
        assert page._embedded.result_stack.currentWidget() is page._embedded.table

        # Finish probing -> streaming bar & skeleton hide cleanly
        page._embedded.controller.busy_changed.emit(False)
        _flush(qapp)
        assert page.is_sniff_loading is False
        assert page.loading_pulse.isHidden()
        assert page.loading_banner.isHidden()

        # 4-theme hot-switch WCAG >= 4.5:1 audit across page pairs AND all table cell foregrounds on card & card2
        model = page._embedded.model
        for th in STUDIO_THEMES:
            studio_theme.apply(th, app=qapp, reduced_motion=True)
            _flush(qapp, 3)
            for label_name, fg_hex, bg_hex in page.theme_contrast_pairs():
                ratio = _contrast_ratio(fg_hex, bg_hex)
                assert ratio >= 4.5, f"Sniff {th} {label_name}: {ratio:.2f} < 4.5 ({fg_hex} on {bg_hex})"
            for row_i in range(model.rowCount()):
                for col_i in (1, 6):
                    fg_val = model.data(model.index(row_i, col_i), Qt.ForegroundRole)
                    if fg_val is not None:
                        fg_hex = QColor(fg_val).name()
                        for surf_tok in ("card", "card2"):
                            bg_hex = studio_theme.token(surf_tok)
                            ratio = _contrast_ratio(fg_hex, bg_hex)
                            assert ratio >= 4.5, f"Sniff table ({row_i},{col_i}) {th} on {surf_tok}: {ratio:.2f}"
    finally:
        studio_theme.apply(prev_theme, app=qapp, reduced_motion=True)
        page.shutdown()
        page.close()
        page.deleteLater()
        host.shutdown()
        _flush(qapp)


# ---------------------------------------------------------------------------
# 4. SubscriptionsPage: First-Load ShimmerSkeleton + Smooth "正在检查 X/Y 个订阅…" + Obsidian Shot
# ---------------------------------------------------------------------------


class _FakeSubSched:
    def __init__(self) -> None:
        self.active_urls: set[str] = set()

    def find_active(self, url: str):
        return object() if url in self.active_urls else None


class _FakeSubHost(QObject):
    subscriptions_changed = Signal()
    library_changed = Signal()
    toast_requested = Signal(str)

    def __init__(self, store: SubscriptionStore):
        super().__init__()
        self.subs = store
        self.subs_loading = False
        self.library = None
        self.s = SimpleNamespace(proxy_for=lambda _scope: "")
        self.sched = _FakeSubSched()
        self.toasts: list[str] = []
        self.toast_requested.connect(self.toasts.append)

    def run_subscriptions_update(self, keys: list[str] | None = None, *, auto: bool = False) -> int:
        targets = [s for s in list(self.subs) if (not keys or s.key in keys) and not s.paused]
        for s in targets:
            self.sched.active_urls.add(s.url)
        return len(targets)


def test_s07_subscriptions_skeleton_batch_progress_and_obsidian_shot(
    qapp: QApplication, tmp_path: Path
) -> None:
    store = SubscriptionStore.load(tmp_path / "subscriptions.json")
    s1, _ = store.add("https://space.bilibili.com/10001", name="视觉志")
    s2, _ = store.add("https://www.youtube.com/@TechCraft", name="TechCraft")
    s3, _ = store.add("https://space.bilibili.com/20002", name="纪录片频道")
    host = _FakeSubHost(store)
    screens = _screen_output_dir(tmp_path)
    prev_theme = studio_theme.name

    page = SubscriptionsPage(host, defer_initial_load=True)
    try:
        studio_theme.apply("obsidian", app=qapp, reduced_motion=True)
        page.resize(1180, 760)
        page.show()
        _flush(qapp)

        # First-load shimmer skeleton placeholder active before initial hydration completes
        assert isinstance(page.loading_skeleton, ShimmerSkeleton)
        assert isinstance(page.kw_loading_skeleton, ShimmerSkeleton)
        assert page.is_loading is True
        assert page.creators_content_stack.currentWidget() is page.loading_skeleton
        assert page.loading_skeleton.isVisible()

        # Hydrate subscriptions -> transitions cleanly from skeleton to populated cards
        page.refresh()
        _flush(qapp)
        assert page.is_loading is False
        assert page.creators_content_stack.currentWidget() is page._creators_scroll
        assert len(page._sub_cards) == 3

        # Start batch refresh across all 3 subscriptions -> smooth "正在检查 X/Y 个订阅…" indicator
        page._update_all()
        _flush(qapp)
        assert page.refresh_progress_bar.isVisible()
        assert page.refresh_progress_lbl.text() == "正在检查 1/3 个订阅…"
        assert page.refresh_prog_widget.value() > 0

        # Complete subscription 1 -> advances to 2/3
        host.sched.active_urls.discard(s1.url)
        page.record_refresh_result(s1.key, ok=True, new_files=2)
        _flush(qapp)
        assert page.refresh_progress_bar.isVisible()
        assert page.refresh_progress_lbl.text() == "正在检查 2/3 个订阅…"

        # Capture required Obsidian screenshot showing active batch refresh progress + cards
        subs_png = screens / "S07_subscriptions_obsidian.png"
        assert page.grab().save(str(subs_png), "PNG")
        assert subs_png.is_file() and subs_png.stat().st_size > 2048

        # Complete subscription 2 -> advances to 3/3
        host.sched.active_urls.discard(s2.url)
        page.record_refresh_result(s2.key, ok=True, new_files=0)
        _flush(qapp)
        assert page.refresh_progress_lbl.text() == "正在检查 3/3 个订阅…"

        # Complete subscription 3 -> progress bar hides cleanly
        host.sched.active_urls.discard(s3.url)
        page.record_refresh_result(s3.key, ok=True, new_files=1)
        _flush(qapp)
        assert page.refresh_progress_bar.isHidden()

        # 4-theme contrast check on SubscriptionsPage
        for th in STUDIO_THEMES:
            studio_theme.apply(th, app=qapp, reduced_motion=True)
            _flush(qapp, 2)
            toks = TOKENS[th]
            assert wcag_contrast_ratio(toks["text"], toks["card"]) >= 4.5
            assert wcag_contrast_ratio(toks["muted"], toks["card"]) >= 4.5
            err_fg = ensure_wcag_contrast(toks["err"], toks["err_bg"], 4.5)
            assert wcag_contrast_ratio(err_fg, toks["err_bg"]) >= 4.5
    finally:
        studio_theme.apply(prev_theme, app=qapp, reduced_motion=True)
        page.shutdown()
        page.close()
        page.deleteLater()
        _flush(qapp)


# ---------------------------------------------------------------------------
# 5. LibraryPage & library_model: Grid Skeleton, <16ms showEvent, 1,200-Item Frame Budget,
#    Windows CREATE_NO_WINDOW (0x08000000), Failure Observability & Alabaster Shot
# ---------------------------------------------------------------------------


def test_s07_library_model_windows_create_no_window_injection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert WINDOWS_CREATE_NO_WINDOW == 0x08000000
    assert (_subprocess_creationflags("win32") & WINDOWS_CREATE_NO_WINDOW) == WINDOWS_CREATE_NO_WINDOW
    assert _subprocess_creationflags("linux") == 0
    assert _subprocess_creationflags("darwin") == 0

    run_flags: list[tuple[list[str], int]] = []
    popen_flags: list[tuple[object, int]] = []

    fake_jpg = tmp_path / "frame.jpg"
    img_seed = QImage(120, 90, QImage.Format_RGB32)
    img_seed.fill(QColor(40, 90, 160))
    assert img_seed.save(str(fake_jpg), "JPG")

    class _DoneProc:
        def __init__(self, returncode: int = 0, stdout: str = "") -> None:
            self.returncode = returncode
            self.stdout = stdout

    def _spy_run(cmd, **kwargs):
        run_flags.append((list(cmd), int(kwargs.get("creationflags", 0))))
        if any("format=duration" in str(x) for x in cmd):
            return _DoneProc(0, "12.50\n")
        out_target = Path(cmd[-1])
        out_target.write_bytes(fake_jpg.read_bytes())
        return _DoneProc(0, "")

    def _spy_popen(cmd, **kwargs):
        popen_flags.append((cmd, int(kwargs.get("creationflags", 0))))
        return SimpleNamespace(pid=12345)

    monkeypatch.setattr(lib_model_mod.subprocess, "run", _spy_run)
    monkeypatch.setattr(lib_model_mod.subprocess, "Popen", _spy_popen)

    dummy_video = tmp_path / "sample.mp4"
    dummy_video.write_bytes(b"\x00" * 64)

    dur = probe_video_duration_ffprobe(dummy_video, ffprobe_exe="ffprobe.exe", platform="win32")
    assert dur == pytest.approx(12.5)
    assert len(run_flags) == 1
    assert (run_flags[0][1] & WINDOWS_CREATE_NO_WINDOW) == WINDOWS_CREATE_NO_WINDOW

    thumb_img = extract_video_thumbnail_ffmpeg(
        dummy_video,
        long_side=180,
        ffmpeg_exe="ffmpeg.exe",
        ffprobe_exe="ffprobe.exe",
        platform="win32",
    )
    assert thumb_img is not None and not thumb_img.isNull()
    assert len(run_flags) >= 2
    assert all((fl & WINDOWS_CREATE_NO_WINDOW) == WINDOWS_CREATE_NO_WINDOW for _cmd, fl in run_flags)

    monkeypatch.setattr(lib_model_mod.sys, "platform", "win32")
    assert _reveal_file_or_folder(str(dummy_video)) is True
    assert len(popen_flags) == 1
    assert (popen_flags[0][1] & WINDOWS_CREATE_NO_WINDOW) == WINDOWS_CREATE_NO_WINDOW


def test_s07_library_1200_items_frame_budget_showevent_skeleton_failures_and_alabaster_shot(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dl_dir = tmp_path / "downloads"
    author_dir = dl_dir / "pixiv" / "artist_alpha"
    author_dir.mkdir(parents=True, exist_ok=True)
    seed_img = author_dir / "20250101_WORK001_1.jpg"
    qimg = QImage(96, 72, QImage.Format_RGB32)
    qimg.fill(QColor(58, 112, 178))
    assert qimg.save(str(seed_img), "JPG")

    lib = Library(library_file())
    lib.scan(str(dl_dir))

    opts = S.Settings(out_dir=str(dl_dir), auto_update_kernel=False, check_updates=False, motion_mode="reduced")
    from cozone.gui.studio.engine_host import StudioHost

    host = StudioHost(opts)
    host.adopt_library(lib)
    page = LibraryPage(host)
    screens = _screen_output_dir(tmp_path)
    prev_theme = studio_theme.name
    try:
        assert isinstance(page.loading_skeleton, LibraryGridSkeleton)
        assert isinstance(page.loading_skeleton, ShimmerSkeleton)

        # 1. Grid skeleton state toggle & async filter query
        page.resize(1200, 780)
        page.set_loading(True)
        assert page.gallery_stack.currentWidget() is page.loading_skeleton
        page.refresh_async()
        _wait_until(qapp, lambda: page._query_wk is None and page.gallery_stack.currentWidget() is page.view)
        assert page.model.rowCount() >= 1

        # 2. Populate 1,200 rows into StudioLibraryModel and measure synchronous showEvent < 16ms
        rows_1200 = [
            {
                "id": idx + 1,
                "work_id": f"W{idx + 1:04d}",
                "platform": "pixiv" if idx % 2 == 0 else "bilibili",
                "author": f"Creator_{(idx % 24) + 1}",
                "caption": f"高分辨率视觉作品集 #{idx + 1}",
                "date": "20250214",
                "kinds": "image",
                "first_image": str(seed_img),
                "first_file": str(seed_img),
                "folder": str(author_dir),
                "favorite": 1 if idx % 5 == 0 else 0,
                "is_new": 1 if idx < 4 else 0,
                "n_files": (idx % 6) + 1,
                "size": 1024 * 320 * ((idx % 5) + 1),
                "tags": "插画,精选" if idx % 3 == 0 else "",
            }
            for idx in range(1200)
        ]
        page.hide()
        _flush(qapp)
        page.model.reset_rows(rows_1200, has_more=False)

        t0 = time.perf_counter()
        page.show()
        show_ms = (time.perf_counter() - t0) * 1000.0
        assert show_ms < 16.0, f"LibraryPage synchronous showEvent took {show_ms:.2f}ms (budget < 16ms)"

        # Non-first-screen thumbnail requests are deferred instead of flooding ThumbLoader at once
        page.model.set_visible_row_range(0, 15, overscan=4)
        page.model.set_defer_thumb_requests(False)
        for row_i in range(240):
            _ = page.model.data(page.model.index(row_i, 0), Qt.DecorationRole)
        assert page.model.deferred_request_count >= 180
        assert len(page.model._deferred_requests) >= 180

        # Frame-budgeted 1,000-thumbnail ready burst: coalesces dataChanged and never stalls one frame
        burst_img = QImage(64, 48, QImage.Format_ARGB32)
        burst_img.fill(QColor(76, 132, 196))
        page.model.batched_data_changed_emits = 0
        t_burst = time.perf_counter()
        for idx in range(1000):
            page.model._on_thumb_ready(str(idx + 1), burst_img)
        burst_enqueue_ms = (time.perf_counter() - t_burst) * 1000.0
        assert burst_enqueue_ms < 50.0
        assert len(page.model._ready_queue) > 900, "Burst beyond frame budget must queue for subsequent frames"

        _wait_until(qapp, lambda: len(page.model._ready_queue) == 0, timeout_s=5.0)
        assert page.model.batched_data_changed_emits < 150, (
            f"Expected coalesced range dataChanged << 1000, got {page.model.batched_data_changed_emits}"
        )

        # Capture required Alabaster screenshot of LibraryPage
        studio_theme.apply("alabaster", app=qapp, reduced_motion=True)
        _flush(qapp, 4)
        lib_png = screens / "S07_library_alabaster.png"
        assert page.grab().save(str(lib_png), "PNG")
        assert lib_png.is_file() and lib_png.stat().st_size > 2048

        # 3. Tighten failure observability: never silently pretend delete / rename / export succeeded
        page.refresh()
        _flush(qapp)
        toasts: list[str] = []
        host.toast_requested.connect(toasts.append)

        # 3a. Trash failure surfaces explicit failure toast (never "操作已完成")
        toasts.clear()
        page._op_kind = "trash"
        page._on_op_done(
            {
                "posts": 0,
                "files": 0,
                "captions": 0,
                "bytes": 0,
                "failed": [(str(seed_img), "文件正被其他程序占用")],
                "cancelled": False,
            },
            "",
        )
        assert any("移入回收站失败" in m and "文件正被其他程序占用" in m for m in toasts), toasts
        assert not any(m == "操作已完成" for m in toasts)

        # 3b. Export failure surfaces explicit failure toast (never "操作已完成")
        toasts.clear()
        page._op_kind = "export"
        page._on_op_done(
            {
                "copied": 0,
                "skipped": 0,
                "bytes": 0,
                "failed": [(str(seed_img), "目标磁盘空间不足")],
                "cancelled": False,
                "dest": str(tmp_path / "exp"),
                "files": 1,
            },
            "",
        )
        assert any("导出失败" in m and "目标磁盘空间不足" in m for m in toasts), toasts
        assert not any(m == "操作已完成" for m in toasts)

        # 3c. Rename failure (e.g. target directory already exists or invalid characters) emits failure toast
        conflict_dir = dl_dir / "pixiv" / "existing_artist"
        conflict_dir.mkdir(parents=True, exist_ok=True)
        row0 = page.model.row_at(0)
        assert row0 is not None
        toasts.clear()
        ok_rn, _msg = page.rename_folder_to(row0, "existing_artist", show_modal_alert=False)
        assert ok_rn is False
        assert any("重命名失败" in m for m in toasts), toasts
        assert author_dir.is_dir()

        # 3d. Valid rename succeeds and migrates folder cleanly
        toasts.clear()
        ok_rn2, _msg2 = page.rename_folder_to(row0, "artist_renamed", show_modal_alert=False)
        assert ok_rn2 is True
        assert (dl_dir / "pixiv" / "artist_renamed").is_dir()
    finally:
        studio_theme.apply(prev_theme, app=qapp, reduced_motion=True)
        page.shutdown()
        page.close()
        page.deleteLater()
        host.shutdown()
        lib.close_all()
        _flush(qapp)


# ---------------------------------------------------------------------------
# 6. Full StudioWindow 4-Page + 4-Theme Hot-Switch: 0 Illegal Top-Level Orphan Popups
# ---------------------------------------------------------------------------


def test_s07_workspace_switches_and_4_themes_leave_zero_orphan_top_level_widgets(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(StudioWindow, "_setup_tray", lambda self: None)
    monkeypatch.setattr(StudioWindow, "_setup_browser_bridge", lambda self: None)
    monkeypatch.setattr(StudioWindow, "_setup_net_recovery", lambda self: None)

    opts = S.Settings(
        out_dir=str(tmp_path / "dl"),
        auto_update_kernel=False,
        check_updates=False,
        motion_mode="reduced",
        health_probe=False,
        restore_tasks=False,
        onboarding_state="done",
    )
    baseline_top = {id(w) for w in qapp.topLevelWidgets()}
    win = StudioWindow(opts, start_in_tray=False, resume_restored=False)
    if getattr(win, "page_cinema", None) is not None and hasattr(win.page_cinema, "_init_load_timer"):
        win.page_cinema._init_load_timer.stop()
    prev_theme = studio_theme.name
    try:
        win.resize(1240, 800)
        win.show()
        _flush(qapp)

        allowed_ids = baseline_top | {id(win)}
        for th in STUDIO_THEMES:
            studio_theme.apply(th, app=qapp, reduced_motion=True)
            for page_key in ("capture", "sniff", "subscriptions", "library"):
                win.switch_page(page_key)
                _flush(qapp, 2)
                stray = [
                    f"{w.__class__.__name__}({w.objectName()!r}, visible={w.isVisible()})"
                    for w in qapp.topLevelWidgets()
                    if id(w) not in allowed_ids and w.isVisible()
                ]
                assert not stray, f"Illegal visible top-level orphan widgets on {th}/{page_key}: {stray}"
    finally:
        studio_theme.apply(prev_theme, app=qapp, reduced_motion=True)
        win.shutdown()
        win.close()
        win.deleteLater()
        _flush(qapp, 6)
