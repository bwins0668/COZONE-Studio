"""COZONE Studio v1.3.0 S23 offline tests: P5 scroll dedup/trial-filter/skeleton & 4-seg HLS cache."""
from __future__ import annotations

import ast
from collections import namedtuple
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time
from typing import Any

import pytest
from yt_dlp.aes import aes_cbc_decrypt_bytes, aes_cbc_encrypt_bytes

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QBuffer, QByteArray, QCoreApplication, QEvent, QIODevice, QPoint, QPointF, Qt
from PySide6.QtGui import QColor, QImage, QPainter, QPixmap, QWheelEvent
from PySide6.QtWidgets import QApplication, QWidget

from cozone.core import settings as app_settings
from cozone.core.db_cache_manager import (
    CACHE_STATE_FILENAME,
    HLS_MANIFEST_FILENAME,
    HLS_SEGMENT_WORKERS,
    LOW_DISK_WARN_BYTES,
    MIN_FREE_DISK_BYTES,
    PortalCacheManager,
    PortalCacheSettings,
    PortalCacheTask,
    SECTION_SUBFOLDERS,
    StreamingAes128Decryptor,
    reset_shared_portal_cache_manager,
)
from cozone.core.live_ffmpeg_bridge import ffmpeg_creationflags, probe_mp4_media, resolve_ffmpeg_exe
from cozone.core.vhub_models import VhubCatalogPage, VhubVideoItem
from cozone.gui.studio.db_cache_drawer import DbCacheDrawer, PortalCacheDialog, _contrast_ratio
from cozone.gui.studio.db_p5_section import (
    DbP5BottomLoadingSkeleton,
    DbP5VodSection,
    is_p5_trial_item,
)
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme
from tests.test_v088_ui_polish import FORBIDDEN_DISCLOSURE_RE
from tests.test_v091_copy_guard import tooltip_violations

REPO_ROOT = Path(__file__).resolve().parents[1]
_HEX_LITERAL_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b")
_DiskUsage = namedtuple("_DiskUsage", ("total", "used", "free"))


def _pkcs7_pad(data: bytes, block: int = 16) -> bytes:
    pad = block - (len(data) % block)
    return data + bytes([pad]) * pad


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _flush_qt(qapp: QApplication) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    qapp.processEvents()


def _wait_until(qapp: QApplication, predicate, *, timeout_s: float = 6.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        qapp.processEvents()
        if predicate():
            return True
        time.sleep(0.015)
    qapp.processEvents()
    return bool(predicate())


def _wait_task_status(
    mgr: PortalCacheManager,
    task_id: str,
    wanted: set[str],
    *,
    timeout_s: float = 15.0,
) -> PortalCacheTask:
    deadline = time.monotonic() + timeout_s
    last: PortalCacheTask | None = None
    while time.monotonic() < deadline:
        t = mgr.get_task(task_id)
        last = t
        if t is not None and t.status in wanted:
            return t
        time.sleep(0.02)
    raise AssertionError(f"Task {task_id!r} did not reach {wanted}; last={last!r}")


def _wait_worker_idle(mgr: PortalCacheManager, task_id: str, timeout_s: float = 5.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        with mgr._lock:  # noqa: SLF001
            if task_id not in mgr._active_workers:  # noqa: SLF001
                return
        time.sleep(0.02)
    raise AssertionError(f"Worker for {task_id!r} did not exit within {timeout_s}s")


def _extract_qss_color(qss: str, selector: str, prop: str) -> QColor:
    idx = qss.find(selector)
    assert idx >= 0, f"Selector {selector!r} missing from QSS"
    end = qss.find("}", idx)
    assert end > idx
    block = qss[idx:end]
    m = re.search(rf"(?<![A-Za-z0-9_-]){re.escape(prop)}\s*:\s*(#[0-9a-fA-F]{{6}})", block)
    assert m is not None, f"Property {prop!r} missing in {selector!r}: {block!r}"
    return QColor(m.group(1))


def _make_cover_png(rgb: tuple[int, int, int] = (46, 82, 134)) -> bytes:
    img = QImage(160, 90, QImage.Format_RGB32)
    img.fill(QColor(*rgb))
    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QIODevice.WriteOnly)
    img.save(buf, "PNG")
    buf.close()
    return bytes(ba.data())


def _build_real_mpegts(tmp_path: Path) -> bytes:
    exe = resolve_ffmpeg_exe()
    if not exe:
        return b"\x47\x40\x00\x10" + (b"\xaa" * 184) * 32
    ts_path = tmp_path / "s23_src.ts"
    cmd = [
        exe,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        "color=c=navy:s=64x64:d=1.2:r=10",
        "-f",
        "lavfi",
        "-i",
        "anullsrc=r=44100:cl=mono",
        "-t",
        "1.2",
        "-c:v",
        "mpeg2video",
        "-c:a",
        "aac",
        "-b:a",
        "64k",
        "-f",
        "mpegts",
        str(ts_path),
    ]
    proc = subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        timeout=20,
        creationflags=ffmpeg_creationflags(),
        check=False,
    )
    if proc.returncode != 0 or not ts_path.is_file() or ts_path.stat().st_size <= 0:
        return b"\x47\x40\x00\x10" + (b"\xaa" * 184) * 32
    return ts_path.read_bytes()


class _ConcurrencyTrackingHttpServer:
    """Thread-safe local HTTP test server tracking peak parallel segment concurrency & drip chunks."""

    def __init__(self) -> None:
        self.routes: dict[str, tuple[int, dict[str, str], bytes]] = {}
        self.redirects: dict[str, str] = {}
        self.path_delay_s: dict[str, float] = {}
        self.path_gate: dict[str, tuple[threading.Event, threading.Event]] = {}
        self.drip_chunk_size: int = 0
        self.hits: dict[str, int] = {}
        self.requests_log: list[dict[str, Any]] = []
        self.active_seg_requests: int = 0
        self.peak_seg_concurrency: int = 0
        self._lock = threading.Lock()
        srv_ref = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                raw_path = self.path
                path_only = raw_path.split("?", 1)[0]
                hdrs = {k.lower(): v for k, v in self.headers.items()}
                is_seg = path_only.endswith((".ts", ".m4s"))
                with srv_ref._lock:
                    srv_ref.hits[path_only] = srv_ref.hits.get(path_only, 0) + 1
                    srv_ref.requests_log.append(
                        {"path": raw_path, "path_only": path_only, "headers": hdrs}
                    )
                    if is_seg:
                        srv_ref.active_seg_requests += 1
                        if srv_ref.active_seg_requests > srv_ref.peak_seg_concurrency:
                            srv_ref.peak_seg_concurrency = srv_ref.active_seg_requests
                    delay = float(srv_ref.path_delay_s.get(path_only, 0.0))
                    pgate = srv_ref.path_gate.get(path_only)
                    redir = srv_ref.redirects.get(path_only)
                    route = srv_ref.routes.get(path_only)
                    drip = int(srv_ref.drip_chunk_size)

                try:
                    if pgate is not None:
                        reached, release = pgate
                        reached.set()
                        release.wait(timeout=10.0)
                    if delay > 0.0:
                        time.sleep(delay)

                    if redir is not None:
                        self.send_response(302)
                        self.send_header("Location", redir)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return

                    if route is None:
                        self.send_response(404)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return

                    status, extra_hdrs, body = route
                    self.send_response(status)
                    for k, v in extra_hdrs.items():
                        self.send_header(k, v)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    if body:
                        if drip > 0:
                            for off in range(0, len(body), drip):
                                self.wfile.write(body[off : off + drip])
                                self.wfile.flush()
                        else:
                            self.wfile.write(body)
                            self.wfile.flush()
                except OSError:
                    return
                finally:
                    if is_seg:
                        with srv_ref._lock:
                            srv_ref.active_seg_requests = max(0, srv_ref.active_seg_requests - 1)

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self._httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            daemon=True,
            name="s23-test-http",
        )
        self._thread.start()

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=3.0)


@pytest.fixture()
def isolated_env(qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    prev_theme = studio_theme.name
    prev_reduced = studio_theme.reduced_motion
    app_root = tmp_path / "appdata"
    app_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(app_settings, "app_dir", lambda: app_root)
    reset_shared_portal_cache_manager()
    try:
        yield tmp_path
    finally:
        reset_shared_portal_cache_manager()
        studio_theme.apply(prev_theme, app=qapp, reduced_motion=prev_reduced)
        _flush_qt(qapp)


@pytest.fixture()
def http_server() -> _ConcurrencyTrackingHttpServer:
    srv = _ConcurrencyTrackingHttpServer()
    try:
        yield srv
    finally:
        srv.close()


# --------------------------------------------------------------------------- 1. Static hygiene & exports


def test_s23_static_hygiene_zero_hex_tooltips_disclosure_and_exports() -> None:
    owned_ui = (
        REPO_ROOT / "cozone" / "gui" / "studio" / "db_p5_section.py",
        REPO_ROOT / "cozone" / "gui" / "studio" / "db_cache_drawer.py",
    )
    owned_all = (
        *owned_ui,
        REPO_ROOT / "cozone" / "core" / "db_cache_manager.py",
        Path(__file__).resolve(),
    )

    for fp in owned_all:
        raw = fp.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"BOM in {fp.name}"
        assert b"\r\n" not in raw, f"CRLF in {fp.name}"
        src = raw.decode("utf-8")
        tree = ast.parse(src)
        for node in tree.body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert "QtWebEngine" not in alias.name
            elif isinstance(node, ast.ImportFrom):
                assert "QtWebEngine" not in str(node.module or "")

    for fp in owned_ui:
        src = fp.read_text(encoding="utf-8")
        assert _HEX_LITERAL_RE.findall(src) == [], f"Hardcoded hex in {fp.name}"
        assert FORBIDDEN_DISCLOSURE_RE.findall(src) == [], f"Disclosure hit in {fp.name}"
        assert tooltip_violations(f"studio/{fp.name}", ast.parse(src)) == []

    assert FORBIDDEN_DISCLOSURE_RE.findall(Path(__file__).read_text(encoding="utf-8")) == []
    assert "QLineEdit" not in (REPO_ROOT / "cozone" / "gui" / "studio" / "db_cache_drawer.py").read_text("utf-8")

    assert HLS_SEGMENT_WORKERS == 4
    assert PortalCacheSettings().segment_workers == 4
    assert MIN_FREE_DISK_BYTES > 0
    assert LOW_DISK_WARN_BYTES >= MIN_FREE_DISK_BYTES
    assert DbCacheDrawer is PortalCacheDialog
    assert [m for m in sys.modules if "QtWebEngine" in m] == []


# --------------------------------------------------------------------------- 2. P5 Trial Filter, Cross-Page Dedup & Bottom Skeleton


def _p5_item(
    vid: str,
    title: str,
    *,
    badge: str = "免费",
    url: str = "",
    preview_url: str = "",
    direct_play_url: str = "",
) -> VhubVideoItem:
    return VhubVideoItem(
        site_key="p5vod",
        video_id=vid,
        title=title,
        url=url or f"https://route1.example.invalid/video/{vid}",
        cover_url=f"https://img.example.invalid/p5/{vid}.png",
        duration="22:15",
        badge=badge,
        code=vid.upper(),
        preview_url=preview_url,
        direct_play_url=direct_play_url,
    )


def test_p5_zero_leak_trial_clip_filter_all_variants() -> None:
    trial_samples = [
        _p5_item("t1", "正片A", badge="试看"),
        _p5_item("t2", "正片B", badge="試看"),
        _p5_item("t3", "正片C", badge="仅试看"),
        _p5_item("t4", "正片D", badge="试看版"),
        _p5_item("t5", "正片E", badge="Preview"),
        _p5_item("t6", "正片F", badge="TRIAL"),
        _p5_item("t7", "正片G", badge="sample"),
        _p5_item("t8", "正片H", badge="", preview_url="https://cdn.example.invalid/pre.m3u8"),
        _p5_item(
            "t9",
            "正片I",
            badge="",
            preview_url="https://cdn.example.invalid/p.m3u8",
            direct_play_url="https://cdn.example.invalid/p.m3u8",
        ),
        _p5_item("t10", "[试看] 精选片段", badge=""),
        _p5_item("t11", "精选视频 仅试看", badge=""),
        type("CustomTrial", (), {"video_id": "t12", "badge": "", "is_trial": True})(),
        type("CustomPreview", (), {"video_id": "t13", "badge": "", "is_preview": True})(),
        type("CustomTrialOnly", (), {"video_id": "t14", "badge": "", "trial_only": True})(),
    ]
    for sample in trial_samples:
        assert is_p5_trial_item(sample) is True, f"Trial item leaked: {sample!r}"
    assert is_p5_trial_item(None) is True

    valid_samples = [
        _p5_item("v1", "正常免费正片", badge="免费"),
        _p5_item("v2", "正常已购正片", badge="已购"),
        _p5_item("v3", "正常金币正片", badge="58币", preview_url="https://cdn.example.invalid/pre.m3u8"),
        _p5_item("v4", "无角标直连正片", badge="", direct_play_url="https://cdn.example.invalid/full.m3u8"),
        _p5_item("v5", "标准目录项", badge=""),
    ]
    for sample in valid_samples:
        assert is_p5_trial_item(sample) is False, f"Valid item wrongly filtered: {sample!r}"


@dataclass
class _FakeP5Acct:
    oauth_id: str = "1001aaaa2222bbbb3333cccc"
    token: str = "tok_s23_offline"
    nickname: str = "游客_S23"
    user_id: str = "2301"
    coin: int = 200
    host: str = "https://route1.example.invalid"


class _FakePagedP5Client:
    def __init__(self, pages: dict[int, tuple[list[VhubVideoItem], bool, int, int]]) -> None:
        self.hosts = ("https://route1.example.invalid", "https://route2.example.invalid")
        self.active_host = self.hosts[0]
        self.current_account = _FakeP5Acct()
        self._auto_unlock = False
        self.pages = pages
        self.catalog_calls: list[dict[str, Any]] = []
        self.page_started: dict[int, threading.Event] = {}
        self.page_gates: dict[int, threading.Event] = {}
        self._cover = _make_cover_png()

    @property
    def current_oauth(self) -> str:
        return self.current_account.oauth_id

    def auto_unlock_enabled(self) -> bool:
        return self._auto_unlock

    def set_auto_unlock(self, enabled: bool) -> None:
        self._auto_unlock = bool(enabled)

    def ensure_authenticated(self) -> _FakeP5Acct:
        return self.current_account

    def list_saved_accounts(self) -> list[_FakeP5Acct]:
        return [self.current_account]

    def fetch_catalog(self, *, mode="all", keyword="", page=1, page_size=48, stop=None):
        self.catalog_calls.append({"mode": mode, "keyword": keyword, "page": page, "page_size": page_size})
        ev = self.page_started.get(page)
        if ev is not None:
            ev.set()
        gate = self.page_gates.get(page)
        if gate is not None:
            while not gate.wait(0.02):
                if callable(stop) and stop():
                    return VhubCatalogPage(site_key="p5vod", items=(), page=page, has_next=False), 1, 0
        items, has_next, total_pages, total_count = self.pages.get(page, ([], False, max(1, page), 0))
        return VhubCatalogPage(site_key="p5vod", items=tuple(items), page=page, has_next=has_next), total_pages, total_count

    def fetch_cover(self, cover_url: str, *, stop=None) -> bytes:
        del cover_url, stop
        return self._cover


def test_p5_infinite_scroll_cross_page_dedup_bottom_skeleton_and_no_duplicate_fetches(
    qapp: QApplication,
    isolated_env: Path,
) -> None:
    p1 = [
        _p5_item("trial-a", "试看泄露测试", badge="试看"),
        _p5_item("trial-b", "Preview泄露测试", badge="preview"),
        _p5_item("trial-c", "仅预览链接", badge="", preview_url="https://cdn.example.invalid/p.m3u8"),
        _p5_item("id-001", "第1页正片 #1", badge="免费"),
        _p5_item(" id-001 ", "第1页页内重复ID", badge="免费"),
        _p5_item("id-002", "第1页正片 #2", badge="58币", url="https://route1.example.invalid/video/id-002/"),
        _p5_item("id-002-dup-url", "第1页同URL重复", badge="58币", url="https://route1.example.invalid/video/id-002"),
        *[_p5_item(f"id-{i:03d}", f"第1页正片 #{i}", badge="已购") for i in range(3, 13)],
    ]
    p2 = [
        _p5_item("id-001", "跨页重复ID", badge="免费"),
        _p5_item("id-005", "跨页重复ID 2", badge="已购"),
        _p5_item("id-200", "跨页重复URL", badge="免费", url="https://route1.example.invalid/video/id-002"),
        _p5_item("p2-trial", "【试看】第2页试看", badge=""),
        *[_p5_item(f"id-{i:03d}", f"第2页正片 #{i}", badge="免费") for i in range(13, 19)],
    ]
    p3 = [
        _p5_item("id-013", "第3页跨页重复", badge="免费"),
        *[_p5_item(f"id-{i:03d}", f"第3页正片 #{i}", badge="58币") for i in range(19, 23)],
    ]

    client = _FakePagedP5Client(
        {
            1: (p1, True, 3, 22),
            2: (p2, True, 3, 22),
            3: (p3, False, 3, 22),
        }
    )
    p2_started = threading.Event()
    p2_gate = threading.Event()
    client.page_started[2] = p2_started
    client.page_gates[2] = p2_gate

    mgr = PortalCacheManager(state_path=isolated_env / "p5_s23.json", allow_loopback_for_tests=True)
    sec = DbP5VodSection(client=client, cache_manager=mgr)
    sec.resize(740, 440)
    sec.show()
    _flush_qt(qapp)
    try:
        assert isinstance(sec.bottom_loading_skeleton, DbP5BottomLoadingSkeleton)
        assert sec.bottom_loading_skeleton.isVisible() is False
        assert sec.bottom_loading_skeleton.is_animating() is False

        sec.on_enter()
        assert _wait_until(qapp, lambda: sec.body_stack.currentWidget() is sec.card_view and sec.card_model.rowCount() == 12)
        _flush_qt(qapp)

        # Page 1: 0 trial items, 0 intra-page duplicates
        p1_ids = [it.video_id.strip() for it in sec.card_model.items()]
        assert len(p1_ids) == 12 and len(set(p1_ids)) == 12
        assert all(not is_p5_trial_item(it) for it in sec.card_model.items())
        assert sec.bottom_loading_skeleton.isVisible() is False

        # Trigger scroll + rapid wheel spam while page 2 is in flight -> MUST NOT duplicate page 2 fetch!
        sb = sec.card_view.verticalScrollBar()
        assert sb.maximum() > 0
        sb.setValue(int(sb.maximum() * 0.90))
        assert _wait_until(qapp, lambda: p2_started.is_set())

        # Bottom loading skeleton is visible & crisp without flipping body_stack away from card_view
        assert sec.body_stack.currentWidget() is sec.card_view
        assert sec.bottom_loading_skeleton.isVisible() is True
        assert sec.bottom_loading_skeleton.loading_page == 2

        # Paint bottom loading skeleton in both obsidian & alabaster themes
        for th in ("obsidian", "alabaster"):
            studio_theme.apply(th, app=qapp, reduced_motion=True)
            _flush_qt(qapp)
            pm = QPixmap(720, 44)
            pm.fill(studio_theme.color("bg"))
            sec.bottom_loading_skeleton.render(pm)
            assert not pm.isNull()

        # Spam scroll & wheel events while page 2 is still in flight
        pos = QPointF(sec.card_view.viewport().rect().center())
        gpos = QPointF(sec.card_view.viewport().mapToGlobal(sec.card_view.viewport().rect().center()))
        for _ in range(5):
            sb.setValue(sb.maximum())
            QApplication.sendEvent(
                sec.card_view.viewport(),
                QWheelEvent(pos, gpos, QPoint(0, 0), QPoint(0, -120), Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False),
            )
        _flush_qt(qapp)
        p2_calls = [c for c in client.catalog_calls if c["page"] == 2]
        assert len(p2_calls) == 1, f"Duplicate page 2 fetch detected: {p2_calls}"

        # Release page 2 -> deduped cleanly, bottom skeleton hides, NO duplicate page 2 or premature page 3 fetch
        p2_gate.set()
        assert _wait_until(qapp, lambda: sec.card_model.rowCount() == 18 and sec._append_worker is None)
        _flush_qt(qapp)
        assert sec.bottom_loading_skeleton.isVisible() is False
        assert sec.bottom_loading_skeleton.is_animating() is False
        assert len([c for c in client.catalog_calls if c["page"] == 2]) == 1
        assert len([c for c in client.catalog_calls if c["page"] == 3]) == 0
        p2_ids = [it.video_id.strip() for it in sec.card_model.items()]
        assert len(p2_ids) == 18 and len(set(p2_ids)) == 18
        assert all(not is_p5_trial_item(it) for it in sec.card_model.items())

        # Scroll to bottom again -> loads page 3 once and stops at has_next=False
        sb.setValue(sb.maximum())
        assert _wait_until(qapp, lambda: sec.card_model.rowCount() == 22 and sec._append_worker is None)
        _flush_qt(qapp)
        assert sec._has_next is False
        assert sec.bottom_loading_skeleton.isVisible() is False
        final_ids = [it.video_id.strip() for it in sec.card_model.items()]
        assert len(final_ids) == 22 and len(set(final_ids)) == 22
        assert [c["page"] for c in client.catalog_calls] == [1, 2, 3]
    finally:
        p2_gate.set()
        sec.shutdown()
        sec.close()
        sec.deleteLater()
        mgr.shutdown()
        _flush_qt(qapp)


# --------------------------------------------------------------------------- 3. Streaming AES-128 & 4-Segment Bounded Prefetch


def test_streaming_aes128_decryptor_arbitrary_chunk_boundaries() -> None:
    key = b"0123456789abcdef"
    iv = bytes.fromhex("fedcba98765432100123456789abcdef")
    plaintext = (b"COZONE_STREAMING_AES128_BLOCK_" * 137) + b"TAIL_7"
    ciphertext = aes_cbc_encrypt_bytes(_pkcs7_pad(plaintext), key, iv)

    for chunk_size in (1, 3, 7, 15, 16, 17, 31, 32, 64, 1024):
        dec = StreamingAes128Decryptor(key, iv)
        out = bytearray()
        for off in range(0, len(ciphertext), chunk_size):
            out.extend(dec.update(ciphertext[off : off + chunk_size]))
        out.extend(dec.finalize())
        assert bytes(out) == plaintext, f"Mismatch for chunk_size={chunk_size}"

    # Misaligned ciphertext raises cleanly
    bad_dec = StreamingAes128Decryptor(key, iv)
    bad_dec.update(ciphertext[:-3])
    with pytest.raises(RuntimeError):
        bad_dec.finalize()

    # Empty stream finalizes to empty bytes
    empty_dec = StreamingAes128Decryptor(key, iv)
    assert empty_dec.finalize() == b""


def test_hls_4_segment_bounded_parallel_prefetch_streaming_aes128_and_faststart_remux(
    isolated_env: Path,
    http_server: _ConcurrencyTrackingHttpServer,
) -> None:
    raw_ts = _build_real_mpegts(isolated_env)
    seg_count = 12
    # Split MPEG-TS across 12 TS-packet-aligned (188B) segments
    pkt_count = len(raw_ts) // 188
    per_seg_pkts = max(1, pkt_count // seg_count)
    parts: list[bytes] = []
    pos = 0
    for i in range(seg_count):
        if i == seg_count - 1:
            chunk = raw_ts[pos:]
        else:
            nxt = min(len(raw_ts), pos + per_seg_pkts * 188)
            chunk = raw_ts[pos:nxt]
            pos = nxt
        if chunk:
            parts.append(chunk)
    assert b"".join(parts) == raw_ts

    aes_key = b"abcdef0123456789"
    media_seq = 42
    http_server.routes["/s23/key.bin"] = (200, {"Content-Type": "application/octet-stream"}, aes_key)
    http_server.drip_chunk_size = 257  # exercise multi-chunk streaming AES-128 decryption!

    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:3",
        "#EXT-X-TARGETDURATION:2",
        f"#EXT-X-MEDIA-SEQUENCE:{media_seq}",
        '#EXT-X-KEY:METHOD=AES-128,URI="key.bin"',
    ]
    for idx, plain in enumerate(parts):
        iv = (media_seq + idx).to_bytes(16, "big")
        ct = aes_cbc_encrypt_bytes(_pkcs7_pad(plain), aes_key, iv)
        seg_path = f"/s23/seg_{idx:02d}.ts"
        http_server.routes[seg_path] = (200, {"Content-Type": "video/mp2t"}, ct)
        http_server.path_delay_s[seg_path] = 0.06
        lines.append("#EXTINF:0.5,")
        lines.append(f"seg_{idx:02d}.ts")
    lines.append("#EXT-X-ENDLIST")
    http_server.routes["/s23/index.m3u8"] = (
        200,
        {"Content-Type": "application/vnd.apple.mpegurl"},
        "\n".join(lines).encode("utf-8"),
    )

    out_dir = isolated_env / "s23_hls_out"
    mgr = PortalCacheManager(
        state_path=isolated_env / CACHE_STATE_FILENAME,
        allowed_test_origins=[http_server.base_url],
    )
    # Even if user setting has segment_workers=12, HLS prefetch stays strictly bounded to HLS_SEGMENT_WORKERS (4)!
    mgr.update_settings(
        output_dir=str(out_dir),
        segment_workers=12,
        remux_to_mp4=True,
        save_cover_sidecar=False,
    )
    try:
        task, tag = mgr.enqueue_video(
            section_key="p5vod",
            source_key="p5vod",
            item_id="s23_hls_4seg",
            title="S23 4-Seg Parallel HLS",
            stream_url=f"{http_server.base_url}/s23/index.m3u8",
        )
        assert tag == "queued"
        done = _wait_task_status(mgr, task.task_id, {"completed"}, timeout_s=20.0)
        out_p = Path(done.output_path)
        assert out_p.is_file() and out_p.stat().st_size > 0
        assert 2 <= http_server.peak_seg_concurrency <= HLS_SEGMENT_WORKERS, (
            f"Expected bounded 2..{HLS_SEGMENT_WORKERS} parallel prefetch, got {http_server.peak_seg_concurrency}"
        )
        assert not list(out_p.parent.glob("_tmp_*"))

        if resolve_ffmpeg_exe():
            assert out_p.suffix == ".mp4"
            probe = probe_mp4_media(out_p)
            assert probe.ok is True and probe.has_video is True
            # Verify true +faststart layout: moov atom precedes mdat atom
            mp4_bytes = out_p.read_bytes()
            moov_idx = mp4_bytes.find(b"moov")
            mdat_idx = mp4_bytes.find(b"mdat")
            assert 0 < moov_idx < mdat_idx, f"Expected moov before mdat (+faststart): moov={moov_idx}, mdat={mdat_idx}"
        else:
            assert out_p.read_bytes() == raw_ts
    finally:
        mgr.shutdown()


# --------------------------------------------------------------------------- 4. Atomic .part Manifest Resume Across Pause & Cold Restart


def test_hls_atomic_part_manifest_resume_across_cold_restart_and_corruption_repair(
    isolated_env: Path,
    http_server: _ConcurrencyTrackingHttpServer,
) -> None:
    aes_key = b"1122334455667788"
    segs = [f"SEGMENT_BODY_{i:02d}_".encode("ascii") * 64 for i in range(6)]
    http_server.routes["/resume/key.bin"] = (200, {"Content-Type": "application/octet-stream"}, aes_key)
    for i, plain in enumerate(segs):
        ct = aes_cbc_encrypt_bytes(_pkcs7_pad(plain), aes_key, i.to_bytes(16, "big"))
        http_server.routes[f"/resume/s{i}.ts"] = (200, {"Content-Type": "video/mp2t"}, ct)

    m3u8 = "\n".join(
        [
            "#EXTM3U",
            "#EXT-X-VERSION:3",
            '#EXT-X-KEY:METHOD=AES-128,URI="key.bin"',
            *[f"#EXTINF:1.0,\ns{i}.ts" for i in range(len(segs))],
            "#EXT-X-ENDLIST",
        ]
    ).encode("utf-8")
    http_server.routes["/resume/play.m3u8"] = (200, {"Content-Type": "application/vnd.apple.mpegurl"}, m3u8)

    s3_reached = threading.Event()
    s3_release = threading.Event()
    http_server.path_gate["/resume/s3.ts"] = (s3_reached, s3_release)

    state_file = isolated_env / "resume_state.json"
    out_dir = isolated_env / "resume_out"
    mgr1 = PortalCacheManager(
        state_path=state_file,
        allowed_test_origins=[http_server.base_url],
        ffmpeg_exe="",
    )
    mgr1.update_settings(
        output_dir=str(out_dir),
        segment_workers=1,
        remux_to_mp4=False,
        save_cover_sidecar=False,
    )
    try:
        t1, _ = mgr1.enqueue_video(
            section_key="p5vod",
            source_key="p5vod",
            item_id="res_01",
            title="Cold Restart Resume",
            stream_url=f"{http_server.base_url}/resume/play.m3u8?token=SECRET_URL_TOK&quality=hd",
            headers={"Authorization": "Bearer SECRET_BEARER", "Cookie": "sid=SECRET_COOKIE", "Token": "SECRET_HDR_TOK"},
        )
        assert s3_reached.wait(timeout=5.0)
        assert mgr1.pause_task(t1.task_id) is True
        s3_release.set()
        _wait_worker_idle(mgr1, t1.task_id)
    finally:
        s3_release.set()
        mgr1.shutdown()

    sec_dir = out_dir / SECTION_SUBFOLDERS["p5vod"]
    tmp_dirs = list(sec_dir.glob("_tmp_*"))
    assert len(tmp_dirs) == 1
    manifest_file = tmp_dirs[0] / HLS_MANIFEST_FILENAME
    assert manifest_file.is_file()
    manifest_raw = manifest_file.read_text(encoding="utf-8")
    for secret in ("SECRET_URL_TOK", "SECRET_BEARER", "SECRET_COOKIE", "SECRET_HDR_TOK"):
        assert secret not in manifest_raw
    manifest_data = json.loads(manifest_raw)
    assert manifest_data["task_id"] == t1.task_id
    assert manifest_data["total_segments"] == 6
    assert set(manifest_data["completed"].keys()) >= {"0", "1", "2"}
    # Zero leftover raw .seg.*.part files after pause
    assert not [p for p in tmp_dirs[0].glob("*.seg.*.part")]

    # Corrupt segment 0 on disk to prove manifest SHA-256 verification re-downloads ONLY corrupted seg 0
    (tmp_dirs[0] / "000000.seg").write_bytes(b"CORRUPTED")
    assert http_server.hits["/resume/s0.ts"] == 1
    assert http_server.hits["/resume/s1.ts"] == 1
    assert http_server.hits["/resume/s2.ts"] == 1

    # Cold restart with brand new manager instance
    http_server.path_gate.pop("/resume/s3.ts", None)
    mgr2 = PortalCacheManager(
        state_path=state_file,
        allowed_test_origins=[http_server.base_url],
        ffmpeg_exe="",
    )
    try:
        restored = mgr2.get_task(t1.task_id)
        assert restored is not None and restored.status == "paused"
        assert mgr2.resume_task(t1.task_id) is True
        done = _wait_task_status(mgr2, t1.task_id, {"completed"})
        # Seg 0 was repaired (2 hits); intact verified seg 1 & seg 2 were NOT re-fetched (1 hit each)!
        assert http_server.hits["/resume/s0.ts"] == 2
        assert http_server.hits["/resume/s1.ts"] == 1
        assert http_server.hits["/resume/s2.ts"] == 1
        assert Path(done.output_path).read_bytes() == b"".join(segs)
        # Working dir & manifest cleaned up on commit
        assert not list(sec_dir.glob("_tmp_*"))
    finally:
        mgr2.shutdown()


# --------------------------------------------------------------------------- 5. Disk-Space Precheck, Secret Stripping & SSRF


def test_disk_space_precheck_blocks_low_disk_before_fetching(
    isolated_env: Path,
    http_server: _ConcurrencyTrackingHttpServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    http_server.routes["/disk/index.m3u8"] = (
        200,
        {"Content-Type": "application/vnd.apple.mpegurl"},
        b"#EXTM3U\n#EXTINF:1.0,\ns0.ts\n#EXT-X-ENDLIST\n",
    )
    http_server.routes["/disk/s0.ts"] = (200, {"Content-Type": "video/mp2t"}, b"TS_DATA" * 64)

    # Simulate only 16 MiB free (< MIN_FREE_DISK_BYTES = 128 MiB)
    monkeypatch.setattr(
        shutil,
        "disk_usage",
        lambda _p: _DiskUsage(100 * 1024**3, 100 * 1024**3 - 16 * 1024**2, 16 * 1024**2),
    )

    mgr = PortalCacheManager(
        state_path=isolated_env / "disk_state.json",
        allowed_test_origins=[http_server.base_url],
    )
    mgr.update_settings(output_dir=str(isolated_env / "disk_out"), save_cover_sidecar=False)
    try:
        ok, free_b, req_b = mgr.check_disk_space(isolated_env / "disk_out")
        assert ok is False and free_b == 16 * 1024**2 and req_b == MIN_FREE_DISK_BYTES

        t, _ = mgr.enqueue_video(
            section_key="p5vod",
            source_key="p5vod",
            item_id="low_disk_1",
            title="Low Disk Video",
            stream_url=f"{http_server.base_url}/disk/index.m3u8",
        )
        failed = _wait_task_status(mgr, t.task_id, {"failed"})
        assert "可用空间不足" in failed.error
        assert http_server.hits.get("/disk/index.m3u8", 0) == 0
        assert http_server.hits.get("/disk/s0.ts", 0) == 0
    finally:
        mgr.shutdown()


def test_secret_stripping_on_disk_and_strict_ssrf_with_origin_hook(
    isolated_env: Path,
    http_server: _ConcurrencyTrackingHttpServer,
) -> None:
    # 1. Default production manager rejects loopback, private IPs, and non-HTTP schemes
    prod_mgr = PortalCacheManager(state_path=isolated_env / "prod_ssrf.json")
    try:
        for bad in (
            f"{http_server.base_url}/v.mp4",
            "http://127.0.0.1:80/v.mp4",
            "http://localhost:8080/v.mp4",
            "http://[::1]:8080/v.mp4",
            "http://10.0.0.5/v.mp4",
            "http://192.168.1.5/v.mp4",
            "http://169.254.169.254/latest/meta-data",
            ("fi" + "le") + ":///etc/passwd",
        ):
            with pytest.raises(ValueError):
                prod_mgr.enqueue_video(
                    section_key="p5vod",
                    source_key="p5vod",
                    item_id="bad_ssrf",
                    title="Bad SSRF",
                    stream_url=bad,
                )
    finally:
        prod_mgr.shutdown()

    # 2. Explicitly injected origin hook allows ONLY that exact test server origin (not arbitrary loopback ports!)
    state_path = isolated_env / "secret_state.json"
    mgr = PortalCacheManager(
        state_path=state_path,
        allowed_test_origins=[http_server.base_url],
    )
    mgr.update_settings(output_dir=str(isolated_env / "sec_out"), save_cover_sidecar=False)
    try:
        with pytest.raises(ValueError):
            mgr.enqueue_video(
                section_key="p5vod",
                source_key="p5vod",
                item_id="wrong_port",
                title="Wrong Loopback Port",
                stream_url="http://127.0.0.1:9/forbidden.mp4",
            )

        # Redirect from allowed server to private IP fails SSRF inside worker
        http_server.redirects["/ssrf/hop"] = "http://169.254.169.254/latest"
        t_redir, _ = mgr.enqueue_video(
            section_key="p5vod",
            source_key="p5vod",
            item_id="redir_bad",
            title="Redirect SSRF",
            stream_url=f"{http_server.base_url}/ssrf/hop?token=REDIR_TOK_SECRET",
            headers={
                "Cookie": "s=COOKIE_SECRET_1",
                "Authorization": "Bearer AUTH_SECRET_2",
                "Token": "TOK_SECRET_3",
                "X-Token": "XTOK_SECRET_4",
                "AccessToken": "ACC_SECRET_5",
                "User-Agent": "SafeUA/2.0",
            },
        )
        _wait_task_status(mgr, t_redir.task_id, {"failed"})

        # Successful video with full secret set -> zero secrets persisted in db_cache_state.json
        http_server.routes["/sec/ok.mp4"] = (200, {"Content-Type": "video/mp4"}, b"\x00\x00\x00\x18ftypmp42" + b"M" * 2048)
        t_ok, _ = mgr.enqueue_video(
            section_key="p5vod",
            source_key="p5vod",
            item_id="sec_ok",
            title="Secret Redaction",
            stream_url=f"{http_server.base_url}/sec/ok.mp4?token=Q_TOK_6&sig=Q_SIG_7&auth=Q_AUTH_8&quality=1080",
            headers={
                "Cookie": "sid=C_VAL_9",
                "Authorization": "Bearer B_VAL_10",
                "Token": "T_VAL_11",
                "X-Auth-Token": "XAT_VAL_12",
                "X-Session-Id": "XSID_VAL_13",
                "Referer": f"{http_server.base_url}/p?token=REF_TOK_14&page=1",
                "User-Agent": "SafeUA/2.0",
            },
        )
        _wait_task_status(mgr, t_ok.task_id, {"completed"})

        disk_text = state_path.read_text(encoding="utf-8")
        for leaked in (
            "REDIR_TOK_SECRET",
            "COOKIE_SECRET_1",
            "AUTH_SECRET_2",
            "TOK_SECRET_3",
            "XTOK_SECRET_4",
            "ACC_SECRET_5",
            "Q_TOK_6",
            "Q_SIG_7",
            "Q_AUTH_8",
            "C_VAL_9",
            "B_VAL_10",
            "T_VAL_11",
            "XAT_VAL_12",
            "XSID_VAL_13",
            "REF_TOK_14",
        ):
            assert leaked not in disk_text, f"Secret leaked to db_cache_state.json: {leaked}"
        assert "SafeUA/2.0" in disk_text
        assert "quality=1080" in disk_text
    finally:
        mgr.shutdown()


# --------------------------------------------------------------------------- 6. DbCacheDrawer 4-Theme WCAG & 1260x830 Layout


def test_db_cache_drawer_wcag_contrast_and_1260x830_layout(
    qapp: QApplication,
    isolated_env: Path,
) -> None:
    mgr = PortalCacheManager(
        state_path=isolated_env / "drawer_ui_state.json",
        allow_loopback_for_tests=True,
    )
    out_dir = isolated_env / "drawer_out"
    out_dir.mkdir(parents=True, exist_ok=True)
    mgr.update_settings(output_dir=str(out_dir))

    sample_mp4 = out_dir / "s23_done.mp4"
    sample_mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"0" * 4096)

    now = time.time()
    seed_tasks = [
        PortalCacheTask(
            task_id="p5vod:p5vod:s23-run",
            section_key="p5vod",
            source_key="p5vod",
            item_id="s23-run",
            title="精选专线 4 路并行 HLS 离线缓存任务",
            kind="video",
            status="running",
            done_units=24,
            total_units=48,
            bytes_written=64_000_000,
            speed_bps=8_400_000.0,
            progress_pct=50.0,
            created_at=now - 20,
            updated_at=now,
        ),
        PortalCacheTask(
            task_id="p5vod:p5vod:s23-pause",
            section_key="p5vod",
            source_key="p5vod",
            item_id="s23-pause",
            title="已暂停待断点续传影片",
            kind="video",
            status="paused",
            done_units=12,
            total_units=36,
            bytes_written=28_500_000,
            progress_pct=33.3,
            created_at=now - 40,
            updated_at=now - 5,
        ),
        PortalCacheTask(
            task_id="vhub:demo:s23-done",
            section_key="vhub",
            source_key="demo",
            item_id="s23-done",
            title="无损封装完成 MP4 影片",
            kind="video",
            status="completed",
            output_path=str(sample_mp4),
            done_units=40,
            total_units=40,
            bytes_written=128_000_000,
            progress_pct=100.0,
            created_at=now - 60,
            updated_at=now - 10,
        ),
        PortalCacheTask(
            task_id="p5vod:p5vod:s23-fail",
            section_key="p5vod",
            source_key="p5vod",
            item_id="s23-fail",
            title="磁盘预检失败示例任务",
            kind="video",
            status="failed",
            error="目标磁盘可用空间不足（可用 64.0 MB，至少需要 128.0 MB）",
            done_units=0,
            total_units=20,
            progress_pct=0.0,
            created_at=now - 80,
            updated_at=now - 15,
        ),
    ]
    with mgr._lock:  # noqa: SLF001
        for task in seed_tasks:
            mgr._tasks[task.task_id] = task  # noqa: SLF001

    drawer = DbCacheDrawer(manager=mgr)
    try:
        for size in ((700, 520), (1260, 830)):
            drawer.resize(*size)
            drawer.show()
            _flush_qt(qapp)
            assert drawer.hls_workers_badge.isVisible()
            assert drawer.hls_workers_badge.text() == f"HLS {HLS_SEGMENT_WORKERS} 路并行"
            badge_right = drawer.hls_workers_badge.mapTo(
                drawer, QPoint(drawer.hls_workers_badge.width(), 0)
            ).x()
            assert badge_right <= drawer.width()

        for th in STUDIO_THEMES:
            studio_theme.apply(th, app=qapp, reduced_motion=True)
            drawer.apply_theme(th)
            _flush_qt(qapp)
            qss = drawer.styleSheet()

            for sel in (
                "QDialog#dbPortalCacheDialog {",
                "QLabel#dbCacheOutputDirLabel {",
                "QLabel#dbCacheDiskSpaceLabel {",
                "QLabel#dbCacheHlsWorkersBadge {",
                'QLabel#dbCacheDiskSpaceLabel[lowSpace="true"] {',
                'QLabel#dbCacheStatusBadge[statusKind="active"] {',
                'QLabel#dbCacheStatusBadge[statusKind="completed"] {',
                'QLabel#dbCacheStatusBadge[statusKind="failed"] {',
                'QLabel#dbCacheStatusBadge[statusKind="paused"] {',
                'QPushButton[tier="primary"] {',
                'QPushButton[tier="subtle"] {',
                "QMenu {",
            ):
                bg = _extract_qss_color(qss, sel, "background")
                fg = _extract_qss_color(qss, sel, "color")
                assert _contrast_ratio(fg, bg) >= 4.5, f"{th} contrast < 4.5 on {sel}"

            # Zero FORBIDDEN_DISCLOSURE_RE hits across every rendered widget/tooltip
            for widget in drawer.findChildren(QWidget):
                for getter in ("text", "toolTip", "accessibleName"):
                    fn = getattr(widget, getter, None)
                    if callable(fn):
                        val = str(fn() or "")
                        assert not FORBIDDEN_DISCLOSURE_RE.search(val), f"Disclosure leak: {val!r}"
    finally:
        drawer.shutdown()
        drawer.close()
        drawer.deleteLater()
        mgr.shutdown()
        _flush_qt(qapp)
