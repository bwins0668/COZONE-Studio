"""Offline GUI and end-to-end local cache tests for DbP5VodSection (v1.1.4)."""
from __future__ import annotations

import ast
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import re
import sys
import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest
from PySide6.QtCore import QBuffer, QByteArray, QCoreApplication, QEvent, QIODevice, QPoint, Qt
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMenu

from cozone.core.db_cache_manager import (
    PortalCacheManager,
    reset_shared_portal_cache_manager,
)
from cozone.core.vhub_models import (
    VhubCatalogPage,
    VhubStreamCandidate,
    VhubStreamResult,
    VhubVideoItem,
)
from cozone.core.vhub_p5_mask import get_p5_cover_mask, is_valid_image_bytes
from cozone.gui.studio import db_cache_drawer
from cozone.gui.studio.db_p5_section import KEY, DbP5AccountDialog, DbP5VodSection
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme
from cozone.gui.studio.vhub_browser import _contrast_ratio
from cozone.gui.studio.vhub_player_bridge import VhubPlayerBridge

REPO_ROOT = Path(__file__).resolve().parents[1]
SECTION_FILE = REPO_ROOT / "cozone" / "gui" / "studio" / "db_p5_section.py"

_HEX_LITERAL_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b")
_FORBIDDEN_COPY_RE = re.compile(
    r"COZONE|Studio|OmniGrab|五击|连点|隐藏|极致|极速|高定|奢华|无缝|智能|一键|全新|沉浸|"
    r"旗舰|专业级|影院级|主机级|赋能|打造|秒播|秒开|丝滑|焕新|强大|轻松|畅享|畅听|闭环|顺手|无感|投喂|母带馆|剧院舞台"
)
_FORBIDDEN_BRAND_LOWER = ("j" + "avdb",)


def _make_cover_jpeg(r: int = 44, g: int = 92, b: int = 160) -> bytes:
    img = QImage(320, 180, QImage.Format_RGB32)
    img.fill(QColor(r, g, b))
    p = QPainter(img)
    p.fillRect(24, 24, 272, 132, QColor(min(255, r + 42), min(255, g + 34), min(255, b + 28)))
    p.end()
    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QIODevice.WriteOnly)
    img.save(buf, "JPG", 90)
    buf.close()
    raw = bytes(ba.data())
    assert raw.startswith(b"\xff\xd8\xff")
    return raw


def _xor_mask_bytes(plain: bytes) -> bytes:
    mask = get_p5_cover_mask()
    n = min(len(plain), len(mask))
    masked = (
        (int.from_bytes(plain[:n], "little") ^ int.from_bytes(mask[:n], "little")).to_bytes(n, "little")
        + plain[n:]
    )
    assert not is_valid_image_bytes(masked)
    return masked


class _LoopbackMediaServer:
    """In-process loopback HTTP server for HLS playlists and segments."""

    def __init__(self, routes: dict[str, tuple[int, str, bytes]]) -> None:
        self._routes = dict(routes)
        self.requests: list[str] = []
        self._lock = threading.Lock()
        parent = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                with parent._lock:
                    parent.requests.append(self.path)
                entry = parent._routes.get(self.path)
                if entry is None:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                status, ctype, body = entry
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if body:
                    self.wfile.write(body)

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self._httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=2.0)


@dataclass
class _FakeAccount:
    oauth_id: str
    token: str
    nickname: str = "游客_1001"
    user_id: str = "1001"
    coin: int = 80
    host: str = "https://route1.example.test"


class _FakeP5Client:
    """Offline P5 client fake supporting catalog, purchased pages, stream resolve, and covers."""

    def __init__(
        self,
        *,
        signed_in: bool = True,
        cover_bytes: bytes | None = None,
        stream_base_url: str = "https://cdn.example.test",
    ) -> None:
        self.hosts: tuple[str, ...] = (
            "https://route1.example.test",
            "https://route2.example.test",
            "https://route3.example.test",
        )
        self.active_host: str = self.hosts[0]
        self._auto_unlock: bool = False
        self._cover_bytes = cover_bytes if cover_bytes is not None else _make_cover_jpeg()
        self._stream_base_url = stream_base_url.rstrip("/")

        self.current_account: _FakeAccount | None = (
            _FakeAccount(
                oauth_id="1001aaaa2222bbbb3333cccc",
                token="tok_p5_cache_test",
                nickname="游客_1001",
                user_id="1001",
                coin=80,
                host=self.active_host,
            )
            if signed_in
            else None
        )
        self.saved_accounts: dict[str, _FakeAccount] = (
            {self.current_account.oauth_id: self.current_account}
            if self.current_account is not None
            else {}
        )

        self.resolve_mode: str = "full"  # "full" | "preview" | "unlocked" | "error"
        self.purchased_pages: dict[int, list[VhubVideoItem]] = {}
        self.catalog_calls: list[dict[str, Any]] = []
        self.resolve_calls: list[dict[str, Any]] = []
        self.cover_calls: list[str] = []

    @property
    def current_oauth(self) -> str:
        return self.current_account.oauth_id if self.current_account is not None else ""

    def auto_unlock_enabled(self) -> bool:
        return bool(self._auto_unlock)

    def set_auto_unlock(self, enabled: bool) -> None:
        self._auto_unlock = bool(enabled)

    def set_preferred_host(self, host: str) -> None:
        self.active_host = str(host)

    def ensure_authenticated(self) -> _FakeAccount | None:
        return self.current_account

    def list_saved_accounts(self) -> list[_FakeAccount]:
        return list(self.saved_accounts.values())

    def refresh_account(self) -> _FakeAccount | None:
        return self.current_account

    def fetch_catalog(
        self,
        *,
        mode: str = "all",
        keyword: str = "",
        page: int = 1,
        page_size: int = 24,
        stop=None,
    ) -> tuple[VhubCatalogPage, int, int]:
        self.catalog_calls.append(
            {"mode": mode, "keyword": keyword, "page": page, "page_size": page_size}
        )
        if callable(stop) and stop():
            return VhubCatalogPage(site_key="p5vod", items=(), page=page, has_next=False), 1, 0
        if mode == "purchased" and self.purchased_pages:
            items = tuple(self.purchased_pages.get(page, ()))
            total_pages = max(self.purchased_pages.keys())
            total_count = sum(len(v) for v in self.purchased_pages.values())
            return (
                VhubCatalogPage(
                    site_key="p5vod",
                    items=items,
                    page=page,
                    has_next=(page < total_pages),
                ),
                total_pages,
                total_count,
            )

        items = tuple(
            VhubVideoItem(
                site_key="p5vod",
                video_id=f"p5-{mode}-{page}-{idx}",
                title=f"专线测试视频 #{idx + 1}",
                url=f"{self.active_host}/video/p5-{mode}-{page}-{idx}",
                cover_url=f"https://img.example.test/p5/{mode}_{page}_{idx}.jpg",
                duration=f"{10 + idx:02d}:20",
                badge="已购" if idx == 0 else ("免费" if idx % 2 == 0 else "5币"),
                code=f"P5-{page}{idx:02d}",
            )
            for idx in range(4)
        )
        return (
            VhubCatalogPage(site_key="p5vod", items=items, page=page, has_next=False),
            1,
            len(items),
        )

    def resolve_stream(
        self,
        video_id: str,
        *,
        allow_auto_unlock: bool | None = None,
        stop=None,
    ) -> tuple[VhubStreamResult, str]:
        self.resolve_calls.append({"video_id": video_id, "allow_auto_unlock": allow_auto_unlock})
        if callable(stop) and stop():
            raise RuntimeError("已取消")
        if self.resolve_mode == "error":
            raise RuntimeError("当前条目暂无可用在线流地址")
        if self.resolve_mode == "preview":
            url = f"{self._stream_base_url}/preview.m3u8"
            return (
                VhubStreamResult(
                    url=url,
                    headers={"User-Agent": "okhttp/4.12.0"},
                    is_hls=True,
                    candidates=(VhubStreamCandidate(url=url, label="试看片段", quality="HD", is_hls=True),),
                    title=f"试看 {video_id}",
                ),
                "preview",
            )
        url = f"{self._stream_base_url}/index.m3u8"
        return (
            VhubStreamResult(
                url=url,
                headers={"User-Agent": "okhttp/4.12.0"},
                is_hls=True,
                candidates=(VhubStreamCandidate(url=url, label="完整正片", quality="HD", is_hls=True),),
                title=f"正片 {video_id}",
            ),
            self.resolve_mode,
        )

    def fetch_cover(self, cover_url: str, *, stop=None) -> bytes:
        self.cover_calls.append(cover_url)
        if callable(stop) and stop():
            raise RuntimeError("已取消")
        return self._cover_bytes


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _flush_qt(qapp: QApplication) -> None:
    qapp.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    qapp.processEvents()


def _wait_until(qapp: QApplication, predicate, *, timeout_s: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        qapp.processEvents()
        if predicate():
            return True
        time.sleep(0.015)
    qapp.processEvents()
    return bool(predicate())


def _seed_completed_cached_video(
    mgr: PortalCacheManager,
    tmp_path: Path,
    item_id: str,
    title: str = "已缓存视频",
) -> Path:
    out_dir = tmp_path / "seeded_cache"
    out_dir.mkdir(parents=True, exist_ok=True)
    mp4_path = out_dir / f"{item_id}.mp4"
    mp4_path.write_bytes(b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x11" * 128)
    from cozone.core.db_cache_manager import PortalCacheTask

    task_id = f"p5vod:p5vod:{item_id}"
    now = time.time()
    task = PortalCacheTask(
        task_id=task_id,
        section_key="p5vod",
        source_key="p5vod",
        item_id=item_id,
        title=title,
        kind="video",
        status="completed",
        output_path=str(mp4_path),
        progress_pct=100.0,
        bytes_written=mp4_path.stat().st_size,
        created_at=now,
        updated_at=now,
    )
    with mgr._lock:
        mgr._tasks[task_id] = task
    mgr._save_state()
    return mp4_path


def _make_intercepted_bridge(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[VhubPlayerBridge, list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    bridge = VhubPlayerBridge()
    played_online: list[dict[str, Any]] = []
    played_local: list[dict[str, Any]] = []
    cache_contexts: list[dict[str, Any]] = []

    orig_set_ctx = bridge.set_cache_context

    def _wrapped_set_ctx(**kwargs: Any) -> None:
        cache_contexts.append(dict(kwargs))
        orig_set_ctx(**kwargs)

    def _fake_play_stream(item, stream, *, queue=(), expected_gen=None) -> bool:
        if bridge._shut:
            return False
        if expected_gen is not None and expected_gen != bridge.playback_generation:
            return False
        played_online.append({"item": item, "stream": stream, "queue": list(queue)})
        bridge.playback_started.emit(item)
        return True

    def _fake_play_local_file(item, local_path, *, queue=(), section_key="") -> bool:
        if bridge._shut:
            return False
        played_local.append(
            {"item": item, "local_path": str(local_path), "queue": list(queue), "section_key": section_key}
        )
        bridge.playback_started.emit(item)
        return True

    monkeypatch.setattr(bridge, "set_cache_context", _wrapped_set_ctx)
    monkeypatch.setattr(bridge, "play_stream", _fake_play_stream)
    monkeypatch.setattr(bridge, "play_local_file", _fake_play_local_file)
    return bridge, played_online, played_local, cache_contexts


@pytest.fixture
def p5_cache_env(qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    studio_theme.apply("obsidian", app=qapp)
    mgr = PortalCacheManager(
        state_path=tmp_path / "db_cache_state.json",
        allow_loopback_for_tests=True,
        ffmpeg_exe="",
    )
    mgr.update_settings(output_dir=str(tmp_path / "cache_out"))
    client = _FakeP5Client()
    bridge, played_online, played_local, cache_contexts = _make_intercepted_bridge(monkeypatch)
    sec = DbP5VodSection(client=client, player_bridge=bridge, cache_manager=mgr)
    sec.resize(1060, 680)
    sec.show()
    _flush_qt(qapp)
    try:
        yield SimpleNamespace(
            section=sec,
            client=client,
            manager=mgr,
            bridge=bridge,
            played_online=played_online,
            played_local=played_local,
            cache_contexts=cache_contexts,
            tmp_path=tmp_path,
        )
    finally:
        sec.shutdown()
        sec.close()
        sec.deleteLater()
        mgr.shutdown()
        reset_shared_portal_cache_manager()
        _flush_qt(qapp)


# --------------------------------------------------------------------------- 1. Static / Theme / Compact Layout


def test_p5_section_static_copy_guard_and_utf8_lf() -> None:
    raw = SECTION_FILE.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    assert b"\r\n" not in raw
    src = raw.decode("utf-8")
    assert _HEX_LITERAL_RE.findall(src) == []
    assert "QtWebEngine" not in src
    assert KEY == "p5vod"

    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            assert not _FORBIDDEN_COPY_RE.search(node.value), f"L{node.lineno}: {node.value!r}"
            for tok in _FORBIDDEN_BRAND_LOWER:
                assert tok not in node.value.lower(), f"L{node.lineno}: {node.value!r}"
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "setToolTip":
            for arg in node.args:
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    assert len(re.sub(r"\s+", "", arg.value)) <= 20, f"L{node.lineno}: {arg.value!r}"

    assert [m for m in sys.modules if "QtWebEngine" in m] == []


def test_compact_940px_toolbar_and_four_theme_contrast(qapp: QApplication, p5_cache_env) -> None:
    sec: DbP5VodSection = p5_cache_env.section
    sec.resize(940, 620)
    sec.on_enter()
    assert _wait_until(qapp, lambda: sec.body_stack.currentWidget() is sec.card_view)
    _flush_qt(qapp)

    bounds = sec.rect()
    cache_widgets = [
        sec._cache_dir_label,
        sec._cache_dir_btn,
        sec._cache_page_btn,
        sec._cache_purchased_btn,
        sec._cache_queue_btn,
    ]
    rects = []
    for w in cache_widgets:
        assert w.isVisible(), f"{w.objectName()} must be visible at 940x620"
        r = w.rect().translated(w.mapTo(sec, QPoint(0, 0)))
        assert r.width() > 0 and r.height() > 0
        assert bounds.contains(r), f"{w.objectName()} rect {r} clipped outside {bounds}"
        rects.append((w.objectName(), r))
    for i in range(len(rects)):
        for j in range(i + 1, len(rects)):
            assert not rects[i][1].intersects(rects[j][1]), f"Overlap {rects[i][0]} vs {rects[j][0]}"

    def _extract_pair(qss: str, selector: str) -> tuple[str, str]:
        idx = qss.find(selector)
        assert idx >= 0, f"Missing selector {selector}"
        block = qss[idx : qss.find("}", idx)]
        m_bg = re.search(r"background:\s*(#[0-9a-fA-F]{6})", block)
        m_fg = re.search(r"(?<![A-Za-z-])color:\s*(#[0-9a-fA-F]{6})", block)
        return (m_bg.group(1) if m_bg else "", m_fg.group(1) if m_fg else "")

    for theme_name in STUDIO_THEMES:
        studio_theme.apply(theme_name, app=qapp)
        _flush_qt(qapp)
        qss = sec.styleSheet()
        strip_bg, _ = _extract_pair(qss, "QFrame#dbP5CacheStrip {")
        _, dir_fg = _extract_pair(qss, "QLabel#dbP5CacheDirLabel {")
        assert _contrast_ratio(QColor(dir_fg), QColor(strip_bg)) >= 4.5, f"{theme_name} dir label"
        btn_bg, btn_fg = _extract_pair(qss, 'QFrame#dbP5CacheStrip QPushButton[tier="subtle"] {')
        assert _contrast_ratio(QColor(btn_fg), QColor(btn_bg)) >= 4.5, f"{theme_name} cache button"


# --------------------------------------------------------------------------- 2. Toolbar Controls


def test_toolbar_pick_output_dir_and_open_cache_queue(
    qapp: QApplication,
    p5_cache_env,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sec: DbP5VodSection = p5_cache_env.section
    mgr: PortalCacheManager = p5_cache_env.manager
    tmp_path: Path = p5_cache_env.tmp_path

    chosen_dir = tmp_path / "custom_p5_dir"
    chosen_dir.mkdir(parents=True, exist_ok=True)
    pick_calls: list[dict[str, Any]] = []

    def _fake_pick(parent=None, manager=None, *, title="", persist=True) -> str:
        pick_calls.append({"parent": parent, "manager": manager, "persist": persist})
        if persist:
            (manager or mgr).update_settings(output_dir=str(chosen_dir))
        return str(chosen_dir)

    monkeypatch.setattr(db_cache_drawer, "pick_portal_cache_directory", _fake_pick)

    sec._cache_dir_btn.click()
    _flush_qt(qapp)
    assert len(pick_calls) == 1 and pick_calls[0]["persist"] is True
    assert str(chosen_dir) in sec._cache_dir_btn.toolTip()
    assert str(chosen_dir) in sec.state_line.label.text()
    assert mgr.get_settings().output_dir == str(chosen_dir)

    # Open cache queue dialog pre-filtered to p5vod and verify open_item_requested wiring
    opened_dialogs: list[Any] = []
    orig_open = db_cache_drawer.open_portal_cache_dialog

    def _spy_open(parent=None, manager=None, *, section_key="") -> Any:
        dlg = orig_open(parent, manager=manager, section_key=section_key)
        opened_dialogs.append((dlg, section_key))
        return dlg

    monkeypatch.setattr(db_cache_drawer, "open_portal_cache_dialog", _spy_open)

    sec.on_enter()
    assert _wait_until(qapp, lambda: sec.body_stack.currentWidget() is sec.card_view)
    cached_file = _seed_completed_cached_video(mgr, tmp_path, "p5-all-1-0", "专线测试视频 #1")

    sec._cache_queue_btn.click()
    _flush_qt(qapp)
    assert len(opened_dialogs) == 1
    dlg, filter_key = opened_dialogs[0]
    assert filter_key == "p5vod"
    assert dlg.isVisible()

    # Clicking open/play inside the drawer routes to open_cached_item
    dlg.open_item_requested.emit("p5vod", "p5vod", "p5-all-1-0", str(cached_file))
    _flush_qt(qapp)
    assert len(p5_cache_env.played_local) == 1
    assert p5_cache_env.played_local[0]["local_path"] == str(cached_file)
    dlg.close()


def test_toolbar_cache_current_page_uses_lazy_resolver_and_dedups(
    qapp: QApplication,
    p5_cache_env,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sec: DbP5VodSection = p5_cache_env.section
    client: _FakeP5Client = p5_cache_env.client
    mgr: PortalCacheManager = p5_cache_env.manager

    sec.on_enter()
    assert _wait_until(qapp, lambda: sec.body_stack.currentWidget() is sec.card_view)
    assert sec.card_model.rowCount() == 4

    enqueued: list[dict[str, Any]] = []

    def _fake_enqueue(**kwargs: Any):
        item_id = kwargs["item_id"]
        if any(e["item_id"] == item_id for e in enqueued):
            return SimpleNamespace(task_id=f"p5vod:p5vod:{item_id}", status="queued"), "already_queued"
        enqueued.append(kwargs)
        return SimpleNamespace(task_id=f"p5vod:p5vod:{item_id}", status="queued"), "queued"

    monkeypatch.setattr(mgr, "enqueue_video", _fake_enqueue)

    sec._cache_page_btn.click()
    _flush_qt(qapp)

    # All 4 cards enqueued lazily with stream_resolver & cover_fetcher; ZERO synchronous resolve calls!
    assert len(enqueued) == 4
    assert client.resolve_calls == []
    assert "已加入 4 部" in sec.state_line.label.text()
    for call in enqueued:
        assert call["section_key"] == "p5vod"
        assert call["source_key"] == "p5vod"
        assert call["stream_url"] == ""
        assert callable(call["stream_resolver"])
        assert callable(call["cover_fetcher"])

    # Second click deduplicates cleanly
    sec._cache_page_btn.click()
    _flush_qt(qapp)
    assert len(enqueued) == 4
    assert "已在队列" in sec.state_line.label.text()


def test_toolbar_cache_purchased_diff_skips_cached_and_prompts_when_signed_out(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Unsigned client -> clear login prompt & zero catalog calls
    mgr_out = PortalCacheManager(state_path=tmp_path / "out_state.json", allow_loopback_for_tests=True)
    unsigned_client = _FakeP5Client(signed_in=False)
    sec_out = DbP5VodSection(client=unsigned_client, cache_manager=mgr_out)
    try:
        sec_out._cache_purchased_btn.click()
        _flush_qt(qapp)
        assert "请先登录" in sec_out.state_line.label.text()
        assert unsigned_client.catalog_calls == []
    finally:
        sec_out.shutdown()
        sec_out.close()
        sec_out.deleteLater()
        mgr_out.shutdown()
        _flush_qt(qapp)

    # 2. Signed-in client with 2 pages of purchased items (2 cached, 3 uncached)
    mgr = PortalCacheManager(state_path=tmp_path / "in_state.json", allow_loopback_for_tests=True)
    client = _FakeP5Client(signed_in=True)
    client.purchased_pages = {
        1: [
            VhubVideoItem(site_key="p5vod", video_id="pur-1", title="已购 1", url="https://r.test/v/pur-1", cover_url="https://img.test/1.jpg", badge="已购"),
            VhubVideoItem(site_key="p5vod", video_id="pur-2", title="已购 2", url="https://r.test/v/pur-2", cover_url="https://img.test/2.jpg", badge="已购"),
            VhubVideoItem(site_key="p5vod", video_id="pur-3", title="已购 3", url="https://r.test/v/pur-3", cover_url="https://img.test/3.jpg", badge="已购"),
        ],
        2: [
            VhubVideoItem(site_key="p5vod", video_id="pur-4", title="已购 4", url="https://r.test/v/pur-4", cover_url="https://img.test/4.jpg", badge="已购"),
            VhubVideoItem(site_key="p5vod", video_id="pur-5", title="已购 5", url="https://r.test/v/pur-5", cover_url="https://img.test/5.jpg", badge="已购"),
        ],
    }
    _seed_completed_cached_video(mgr, tmp_path, "pur-1", "已购 1")
    _seed_completed_cached_video(mgr, tmp_path, "pur-4", "已购 4")

    enqueued_ids: list[str] = []

    def _spy_enqueue(**kwargs: Any):
        enqueued_ids.append(kwargs["item_id"])
        return SimpleNamespace(task_id=f"p5vod:p5vod:{kwargs['item_id']}", status="queued"), "queued"

    monkeypatch.setattr(mgr, "enqueue_video", _spy_enqueue)

    sec = DbP5VodSection(client=client, cache_manager=mgr)
    try:
        sec._cache_purchased_btn.click()
        assert _wait_until(qapp, lambda: sec._purchased_cache_worker is None and "已加入 3 部已购视频缓存" in sec.state_line.label.text())
        assert enqueued_ids == ["pur-2", "pur-3", "pur-5"]
        assert sec._cache_purchased_btn.isEnabled()

        # Seed the remaining 3 as cached -> reports all cached and enqueues 0
        for vid in ("pur-2", "pur-3", "pur-5"):
            _seed_completed_cached_video(mgr, tmp_path, vid, vid)
        enqueued_ids.clear()
        sec._cache_purchased_btn.click()
        assert _wait_until(qapp, lambda: sec._purchased_cache_worker is None and sec.state_line.label.text() == "全部已购视频均已缓存")
        assert enqueued_ids == []

        # Also support explicit client.fetch_purchased_videos(...) method when present
        extra_item = VhubVideoItem(
            site_key="p5vod",
            video_id="pur-extra-9",
            title="已购扩展 9",
            url="https://r.test/v/pur-extra-9",
            cover_url="https://img.test/9.jpg",
            badge="已购",
        )
        client.fetch_purchased_videos = lambda stop=None: [extra_item]  # type: ignore[attr-defined]
        sec._cache_purchased_btn.click()
        assert _wait_until(
            qapp,
            lambda: sec._purchased_cache_worker is None and "已加入 1 部已购视频缓存" in sec.state_line.label.text(),
        )
        assert enqueued_ids == ["pur-extra-9"]
    finally:
        sec.shutdown()
        sec.close()
        sec.deleteLater()
        mgr.shutdown()
        _flush_qt(qapp)


# --------------------------------------------------------------------------- 3. End-to-End Offline Cache + XOR Cover Unmasking + Badge Sync


def test_quick_cache_icon_end_to_end_hls_xor_cover_and_preview_tag(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plain_jpg = _make_cover_jpeg(60, 128, 196)
    masked_jpg = _xor_mask_bytes(plain_jpg)
    seg_bytes = b"\x47\x40\x00\x10" + b"\xab" * 184

    playlist_full = (
        "#EXTM3U\n"
        "#EXT-X-VERSION:3\n"
        "#EXT-X-TARGETDURATION:4\n"
        "#EXTINF:2.0,\n"
        "/seg0.ts\n"
        "#EXTINF:2.0,\n"
        "/seg1.ts\n"
        "#EXT-X-ENDLIST\n"
    ).encode("utf-8")

    srv = _LoopbackMediaServer(
        {
            "/index.m3u8": (200, "application/vnd.apple.mpegurl", playlist_full),
            "/preview.m3u8": (200, "application/vnd.apple.mpegurl", playlist_full),
            "/seg0.ts": (200, "video/mp2t", seg_bytes),
            "/seg1.ts": (200, "video/mp2t", seg_bytes),
        }
    )
    mgr = PortalCacheManager(
        state_path=tmp_path / "e2e_cache_state.json",
        allow_loopback_for_tests=True,
        ffmpeg_exe="",  # clean .ts fallback so test runs fast & deterministic without spawning ffmpeg
    )
    mgr.update_settings(output_dir=str(tmp_path / "e2e_out"), remux_to_mp4=False, save_cover_sidecar=True)

    # Return XOR-masked cover bytes from fake client so _make_cover_fetcher proves unmasking works!
    client = _FakeP5Client(cover_bytes=masked_jpg, stream_base_url=srv.base_url)
    bridge, played_online, played_local, _ctxs = _make_intercepted_bridge(monkeypatch)
    sec = DbP5VodSection(client=client, player_bridge=bridge, cache_manager=mgr)
    sec.resize(1060, 680)
    sec.show()
    try:
        sec.on_enter()
        assert _wait_until(qapp, lambda: sec.body_stack.currentWidget() is sec.card_view)
        _flush_qt(qapp)

        # Click inside quick-cache icon on row 0 -> MUST emit download_requested and NOT trigger playback!
        dl_rect = sec.card_view.download_button_rect_for_row(0)
        assert not dl_rect.isEmpty()
        QTest.mouseClick(sec.card_view.viewport(), Qt.LeftButton, Qt.NoModifier, dl_rect.center())
        _flush_qt(qapp)
        assert played_online == [] and played_local == []

        first_vid = sec.card_model.item_at(0).video_id
        task_id = f"p5vod:p5vod:{first_vid}"
        assert _wait_until(
            qapp,
            lambda: (t := mgr.get_task(task_id)) is not None and t.status == "completed",
            timeout_s=6.0,
        )
        task = mgr.get_task(task_id)
        assert task is not None and task.is_preview is False
        out_path = Path(task.output_path)
        assert out_path.is_file() and out_path.stat().st_size == len(seg_bytes) * 2
        # Verify unmasked cover sidecar is valid readable JPEG (NOT XOR-masked garbage!)
        cover_path = Path(task.cover_path)
        assert cover_path.is_file()
        saved_cover = cover_path.read_bytes()
        assert saved_cover.startswith(b"\xff\xd8\xff")
        decoded = QImage.fromData(saved_cover)
        assert not decoded.isNull() and decoded.width() == 320 and decoded.height() == 180

        # Badge sync via manager listener automatically marks row 0 as cached
        assert _wait_until(qapp, lambda: sec.card_model.is_cached(0), timeout_s=3.0)

        # Preview stream resolution tags task.is_preview == True
        client.resolve_mode = "preview"
        second_vid = sec.card_model.item_at(1).video_id
        sec.card_view.download_requested.emit(sec.card_model.index(1, 0))
        preview_tid = f"p5vod:p5vod:{second_vid}"
        assert _wait_until(
            qapp,
            lambda: (t := mgr.get_task(preview_tid)) is not None and t.status == "completed",
            timeout_s=6.0,
        )
        preview_task = mgr.get_task(preview_tid)
        assert preview_task is not None and preview_task.is_preview is True
    finally:
        sec.shutdown()
        sec.close()
        sec.deleteLater()
        mgr.shutdown()
        srv.close()
        _flush_qt(qapp)


# --------------------------------------------------------------------------- 4. Context Menu, Offline Playback & Player Wiring


def test_context_menu_custom_dir_local_playback_and_online_override(
    qapp: QApplication,
    p5_cache_env,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sec: DbP5VodSection = p5_cache_env.section
    client: _FakeP5Client = p5_cache_env.client
    mgr: PortalCacheManager = p5_cache_env.manager
    tmp_path: Path = p5_cache_env.tmp_path

    sec.on_enter()
    assert _wait_until(qapp, lambda: sec.body_stack.currentWidget() is sec.card_view)
    _flush_qt(qapp)

    item0 = sec.card_model.item_at(0)
    item1 = sec.card_model.item_at(1)
    cached_file = _seed_completed_cached_video(mgr, tmp_path, item0.video_id, item0.title)
    sec.refresh_cache_badges()
    assert sec.card_model.is_cached(0) is True
    assert sec.card_model.is_cached(1) is False

    # Clicking cached card -> instant local playback with ZERO network calls!
    sec.card_view.clicked.emit(sec.card_model.index(0, 0))
    _flush_qt(qapp)
    assert len(p5_cache_env.played_local) == 1
    assert p5_cache_env.played_local[0]["local_path"] == str(cached_file)
    assert client.resolve_calls == []
    assert sec.state_line.label.text() == "正在播放本地缓存"

    # Right-click cached card -> all 6 actions present, local/reveal enabled
    sec.card_view.card_context_menu_requested.emit(sec.card_model.index(0, 0), QPoint(100, 100))
    _flush_qt(qapp)
    menu = sec._ctx_menu
    assert isinstance(menu, QMenu)
    actions = {a.text(): a for a in menu.actions() if not a.isSeparator()}
    assert set(actions.keys()) == {
        "在线播放",
        "播放本地缓存",
        "缓存到本地",
        "选择目录并缓存…",
        "打开所在目录",
        "打开缓存管理",
    }
    assert actions["播放本地缓存"].isEnabled() is True
    assert actions["打开所在目录"].isEnabled() is True

    # Trigger 打开所在目录
    revealed: list[str] = []
    monkeypatch.setattr(db_cache_drawer, "open_path_in_explorer", lambda p: revealed.append(str(p)) or True)
    actions["打开所在目录"].trigger()
    _flush_qt(qapp)
    assert revealed == [str(cached_file)]

    # Trigger 在线播放 override on cached card -> forces online resolve & wires player cache context
    actions["在线播放"].trigger()
    assert _wait_until(qapp, lambda: len(p5_cache_env.played_online) == 1)
    assert len(client.resolve_calls) == 1
    assert any(
        ctx.get("section_key") == "p5vod"
        and ctx.get("source_key") == "p5vod"
        and ctx.get("item_id") == item0.video_id
        and callable(ctx.get("cover_fetcher"))
        for ctx in p5_cache_env.cache_contexts
    )

    # Right-click uncached card -> local/reveal disabled; 选择目录并缓存… uses persist=False!
    sec.card_view.card_context_menu_requested.emit(sec.card_model.index(1, 0), QPoint(140, 140))
    _flush_qt(qapp)
    menu1 = sec._ctx_menu
    assert isinstance(menu1, QMenu)
    actions1 = {a.text(): a for a in menu1.actions() if not a.isSeparator()}
    assert actions1["播放本地缓存"].isEnabled() is False
    assert actions1["打开所在目录"].isEnabled() is False

    custom_once = tmp_path / "one_off_dir"
    custom_once.mkdir(parents=True, exist_ok=True)
    orig_global_dir = mgr.get_settings().output_dir
    pick_persists: list[bool] = []
    captured_enqueue: list[dict[str, Any]] = []

    def _fake_pick_once(parent=None, manager=None, *, title="", persist=True) -> str:
        pick_persists.append(bool(persist))
        return str(custom_once)

    def _spy_enq(**kwargs: Any):
        captured_enqueue.append(kwargs)
        return SimpleNamespace(task_id="p5vod:p5vod:once", status="queued"), "queued"

    monkeypatch.setattr(db_cache_drawer, "pick_portal_cache_directory", _fake_pick_once)
    monkeypatch.setattr(mgr, "enqueue_video", _spy_enq)

    actions1["选择目录并缓存…"].trigger()
    _flush_qt(qapp)
    assert pick_persists == [False]
    assert mgr.get_settings().output_dir == orig_global_dir
    assert len(captured_enqueue) == 1
    assert captured_enqueue[0]["item_id"] == item1.video_id
    assert captured_enqueue[0]["custom_output_dir"] == str(custom_once)
    assert callable(captured_enqueue[0]["stream_resolver"])
    assert callable(captured_enqueue[0]["cover_fetcher"])

    # open_cached_item works even for an off-page video not in card_model
    offpage_file = _seed_completed_cached_video(mgr, tmp_path, "offpage-999", "离线缓存影片")
    assert sec.open_cached_item("p5vod", "offpage-999", str(offpage_file)) is True
    assert p5_cache_env.played_local[-1]["local_path"] == str(offpage_file)
    assert p5_cache_env.played_local[-1]["item"].title == "离线缓存影片"


# --------------------------------------------------------------------------- 5. Lifecycle, Zero Rogue Popups & v1.1.1/v1.1.2 Preservation


def test_lifecycle_cleanup_zero_leaks_and_preserves_account_dialog_farm_card(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mgr = PortalCacheManager(state_path=tmp_path / "life_state.json", allow_loopback_for_tests=True)
    client = _FakeP5Client()
    bridge, _on, _loc, _ctxs = _make_intercepted_bridge(monkeypatch)
    sec = DbP5VodSection(client=client, player_bridge=bridge, cache_manager=mgr)
    sec.resize(1024, 680)
    sec.show()
    _flush_qt(qapp)

    sec.on_enter()
    assert _wait_until(qapp, lambda: sec.body_stack.currentWidget() is sec.card_view)
    assert sec._unbind_cache_listener is not None

    # Preserve DbP5AccountDialog + v1.1.2 coin-farm card 100%
    dlg = sec.open_account_dialog()
    _flush_qt(qapp)
    assert isinstance(dlg, DbP5AccountDialog)
    assert dlg.farm_start_btn.text() == "开始刷币"
    assert dlg.farm_stop_btn.text() == "停止"
    assert dlg.farm_spin.value() == 100

    # Context menu closes cleanly on handle_escape and on_leave
    sec.card_view.card_context_menu_requested.emit(sec.card_model.index(0, 0), QPoint(120, 120))
    _flush_qt(qapp)
    assert sec._ctx_menu is not None and sec._ctx_menu.isVisible()
    assert sec.handle_escape() is True
    _flush_qt(qapp)
    assert sec._ctx_menu is None

    sec.card_view.card_context_menu_requested.emit(sec.card_model.index(0, 0), QPoint(120, 120))
    _flush_qt(qapp)
    assert sec._ctx_menu is not None
    sec.on_leave()
    _flush_qt(qapp)
    assert sec._ctx_menu is None
    assert not dlg.isVisible()

    # Listener count drops cleanly after shutdown
    with mgr._lock:
        before_listeners = len(mgr._listeners)
    assert before_listeners >= 1

    sec.shutdown()
    sec.shutdown()  # idempotent
    sec.close()
    sec.deleteLater()
    _flush_qt(qapp)

    assert sec._unbind_cache_listener is None
    with mgr._lock:
        after_listeners = len(mgr._listeners)
    assert after_listeners == before_listeners - 1

    # Subsequent manager notifications do not raise
    mgr.update_settings(max_concurrent_tasks=3)
    _flush_qt(qapp)

    rogue = [w for w in QApplication.topLevelWidgets() if w.isVisible()]
    assert rogue == [], f"Leaked visible top-level popups: {rogue!r}"
    mgr.shutdown()
