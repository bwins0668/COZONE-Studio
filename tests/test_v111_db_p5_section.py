"""Offscreen GUI tests for DbP5VodSection and DbP5AccountDialog (v1.1.1, 100% offline)."""
from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path
import re
import sys
import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QPoint
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtWidgets import QApplication, QPushButton, QWidget

from cozone.core.vhub_models import (
    VhubCatalogPage,
    VhubStreamCandidate,
    VhubStreamResult,
    VhubVideoItem,
)
from cozone.gui.studio.db_p5_section import (
    KEY,
    DbP5AccountDialog,
    DbP5VodSection,
    mount_p5vod_section,
)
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


def _make_cover_png(r: int = 44, g: int = 92, b: int = 160) -> bytes:
    from PySide6.QtCore import QBuffer, QByteArray, QIODevice

    img = QImage(160, 90, QImage.Format_RGB32)
    img.fill(QColor(r, g, b))
    p = QPainter(img)
    p.fillRect(16, 16, 128, 58, QColor(min(255, r + 40), min(255, g + 35), min(255, b + 30)))
    p.end()
    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QIODevice.WriteOnly)
    img.save(buf, "PNG")
    buf.close()
    return bytes(ba.data())


@dataclass
class _FakeAccount:
    oauth_id: str
    token: str
    nickname: str = ""
    user_id: str = "1001"
    coin: int = 50
    host: str = "https://route1.example.test"


class _FakeP5Client:
    """Thread-safe offline fake implementing the P5VodClient contract."""

    def __init__(self, *, cover_bytes: bytes | None = None) -> None:
        self.hosts: tuple[str, ...] = (
            "https://route1.example.test",
            "https://route2.example.test",
            "https://route3.example.test",
        )
        self.active_host: str = self.hosts[0]
        self._auto_unlock: bool = False
        self._lock = threading.RLock()
        self._guest_counter = 0
        self._cover_bytes = cover_bytes or _make_cover_png()

        self.current_account = _FakeAccount(
            oauth_id="1001aaaa2222bbbb3333cccc",
            token="tok_initial_secret",
            nickname="游客_1001",
            user_id="1001",
            coin=50,
            host=self.active_host,
        )
        self.saved_accounts: dict[str, _FakeAccount] = {
            self.current_account.oauth_id: self.current_account,
            "2002dddd3333eeee4444ffff": _FakeAccount(
                oauth_id="2002dddd3333eeee4444ffff",
                token="tok_alt_secret",
                nickname="游客_2002",
                user_id="2002",
                coin=120,
                host=self.active_host,
            ),
        }

        self.auth_calls: int = 0
        self.catalog_calls: list[dict[str, Any]] = []
        self.resolve_calls: list[dict[str, Any]] = []
        self.cover_calls: list[str] = []
        self.preferred_host_calls: list[str] = []
        self.auto_unlock_calls: list[bool] = []
        self.refresh_calls: int = 0
        self.guest_calls: int = 0
        self.switch_calls: list[str] = []
        self.remove_calls: list[str] = []

        self.catalog_gate: threading.Event | None = None
        self.catalog_started = threading.Event()
        self.catalog_error: str = ""
        self.force_empty: bool = False
        self.resolve_mode: str = "full"  # "full" | "unlocked" | "preview" | "error"
        self.next_refresh_coin: int | None = None

    @property
    def current_oauth(self) -> str:
        return self.current_account.oauth_id

    def auto_unlock_enabled(self) -> bool:
        return bool(self._auto_unlock)

    def set_auto_unlock(self, enabled: bool) -> None:
        self._auto_unlock = bool(enabled)
        self.auto_unlock_calls.append(self._auto_unlock)

    def set_preferred_host(self, host: str) -> None:
        self.active_host = str(host)
        self.preferred_host_calls.append(self.active_host)

    def ensure_authenticated(self) -> _FakeAccount:
        with self._lock:
            self.auth_calls += 1
            return self.current_account

    def create_random_guest(self) -> _FakeAccount:
        with self._lock:
            self.guest_calls += 1
            self._guest_counter += 1
            oid = f"guest{self._guest_counter:04d}abcdef123456"
            acct = _FakeAccount(
                oauth_id=oid,
                token=f"tok_guest_{self._guest_counter}",
                nickname=f"游客_G{self._guest_counter:03d}",
                user_id=str(3000 + self._guest_counter),
                coin=15,
                host=self.active_host,
            )
            self.saved_accounts[oid] = acct
            self.current_account = acct
            return acct

    def switch_account(self, oauth_id: str) -> _FakeAccount:
        ident = str(oauth_id or "").strip()
        if len(ident) < 12:
            raise ValueError("账号标识过短")
        with self._lock:
            self.switch_calls.append(ident)
            acct = self.saved_accounts.get(ident)
            if acct is None:
                acct = _FakeAccount(
                    oauth_id=ident,
                    token=f"tok_{ident[:6]}",
                    nickname=f"游客_{ident[:4]}",
                    user_id="4001",
                    coin=88,
                    host=self.active_host,
                )
                self.saved_accounts[ident] = acct
            self.current_account = acct
            return acct

    def remove_saved_account(self, oauth_id: str) -> bool:
        with self._lock:
            self.remove_calls.append(oauth_id)
            return self.saved_accounts.pop(oauth_id, None) is not None

    def list_saved_accounts(self) -> list[_FakeAccount]:
        with self._lock:
            return list(self.saved_accounts.values())

    def refresh_account(self) -> _FakeAccount:
        with self._lock:
            self.refresh_calls += 1
            if self.next_refresh_coin is not None:
                self.current_account.coin = self.next_refresh_coin
                self.next_refresh_coin = None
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
        self.catalog_started.set()
        gate = self.catalog_gate
        if gate is not None:
            while not gate.wait(0.02):
                if callable(stop) and stop():
                    return VhubCatalogPage(site_key="p5vod", items=(), page=page, has_next=False), 1, 0
        if callable(stop) and stop():
            return VhubCatalogPage(site_key="p5vod", items=(), page=page, has_next=False), 1, 0
        if self.catalog_error:
            raise RuntimeError(self.catalog_error)
        if self.force_empty or keyword == "__empty__":
            return VhubCatalogPage(site_key="p5vod", items=(), page=page, has_next=False), 1, 0

        badge_map = {"all": "5币", "free": "免费", "purchased": "已购"}
        badge = badge_map.get(mode, "免费")
        prefix = f"[{keyword}] " if keyword else ""
        count = 6
        items = tuple(
            VhubVideoItem(
                site_key="p5vod",
                video_id=f"{mode}-{page}-{idx}",
                title=f"{prefix}专线示例视频 {mode.upper()} 第{page}页 #{idx + 1}",
                url=f"{self.active_host}/video/{mode}-{page}-{idx}",
                cover_url=f"https://img.example.test/cover/{mode}_{page}_{idx}.png",
                duration=f"{12 + idx:02d}:30",
                badge=badge if idx % 2 == 0 else "免费",
                code=f"P5-{page}{idx:02d}",
            )
            for idx in range(count)
        )
        total_pages = 5
        total_count = 120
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

    def resolve_stream(
        self,
        video_id: str,
        *,
        allow_auto_unlock: bool | None = None,
        stop=None,
    ) -> tuple[VhubStreamResult, str]:
        self.resolve_calls.append({"video_id": video_id, "allow_auto_unlock": allow_auto_unlock})
        if callable(stop) and stop():
            raise RuntimeError("cancelled")
        if self.resolve_mode == "error":
            raise RuntimeError("当前条目暂无可用在线流地址")
        if self.resolve_mode == "unlocked":
            with self._lock:
                self.current_account.coin = max(0, self.current_account.coin - 10)
            url = f"https://cdn.example.test/full/{video_id}/index.m3u8"
            stream = VhubStreamResult(
                url=url,
                headers={"User-Agent": "okhttp/4.12.0"},
                is_hls=True,
                candidates=(VhubStreamCandidate(url=url, label="完整版", quality="HD", is_hls=True),),
                title=f"视频 {video_id}",
            )
            return stream, "unlocked"
        if self.resolve_mode == "preview":
            url = f"https://cdn.example.test/preview/{video_id}/index.m3u8"
            stream = VhubStreamResult(
                url=url,
                headers={"User-Agent": "okhttp/4.12.0"},
                is_hls=True,
                candidates=(VhubStreamCandidate(url=url, label="试看片段", quality="HD", is_hls=True),),
                title=f"视频 {video_id}",
            )
            return stream, "preview"
        url = f"https://cdn.example.test/full/{video_id}/index.m3u8"
        stream = VhubStreamResult(
            url=url,
            headers={"User-Agent": "okhttp/4.12.0"},
            is_hls=True,
            candidates=(VhubStreamCandidate(url=url, label="高清", quality="HD", is_hls=True),),
            title=f"视频 {video_id}",
        )
        return stream, "full"

    def fetch_cover(self, cover_url: str, *, stop=None) -> bytes:
        self.cover_calls.append(cover_url)
        if callable(stop) and stop():
            raise RuntimeError("cancelled")
        return self._cover_bytes


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _flush_qt(qapp: QApplication) -> None:
    qapp.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    qapp.processEvents()


def _wait_until(qapp: QApplication, predicate, *, timeout_s: float = 4.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        qapp.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    qapp.processEvents()
    return bool(predicate())


def _make_intercepted_bridge(monkeypatch: pytest.MonkeyPatch) -> tuple[VhubPlayerBridge, list[dict[str, Any]], list[str]]:
    bridge = VhubPlayerBridge()
    played: list[dict[str, Any]] = []
    events: list[str] = []

    def _fake_play_stream(item, stream, *, queue=(), expected_gen=None) -> bool:
        if bridge._shut:
            return False
        if expected_gen is not None and expected_gen != bridge.playback_generation:
            return False
        played.append({"item": item, "stream": stream, "queue": list(queue)})
        bridge.playback_started.emit(item)
        return True

    orig_stop_close = bridge.stop_and_close
    orig_shutdown = bridge.shutdown

    def _wrapped_stop_close() -> None:
        events.append("stop_and_close")
        orig_stop_close()

    def _wrapped_shutdown() -> None:
        events.append("shutdown")
        orig_shutdown()

    monkeypatch.setattr(bridge, "play_stream", _fake_play_stream)
    monkeypatch.setattr(bridge, "stop_and_close", _wrapped_stop_close)
    monkeypatch.setattr(bridge, "shutdown", _wrapped_shutdown)
    return bridge, played, events


@pytest.fixture
def section_env(qapp: QApplication, monkeypatch: pytest.MonkeyPatch):
    studio_theme.apply("obsidian", app=qapp)
    client = _FakeP5Client()
    bridge, played, bridge_events = _make_intercepted_bridge(monkeypatch)
    sec = DbP5VodSection(client=client, player_bridge=bridge)
    sec.resize(1100, 720)
    sec.show()
    _flush_qt(qapp)
    try:
        yield SimpleNamespace(
            section=sec,
            client=client,
            bridge=bridge,
            played=played,
            bridge_events=bridge_events,
        )
    finally:
        sec.shutdown()
        sec.close()
        sec.deleteLater()
        _flush_qt(qapp)


# --------------------------------------------------------------------------- 1. Static / Guard / Theme Invariants


def test_zero_hex_literals_no_webengine_and_copy_guard_invariants() -> None:
    raw_bytes = SECTION_FILE.read_bytes()
    assert not raw_bytes.startswith(b"\xef\xbb\xbf"), "db_p5_section.py must not have UTF-8 BOM"
    assert b"\r\n" not in raw_bytes, "db_p5_section.py must use pure LF line endings"

    src = raw_bytes.decode("utf-8")
    assert _HEX_LITERAL_RE.findall(src) == [], f"Found hardcoded hex colors: {_HEX_LITERAL_RE.findall(src)}"
    assert "QtWebEngine" not in src
    assert KEY == "p5vod"

    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert "QtWebEngine" not in alias.name
        elif isinstance(node, ast.ImportFrom):
            assert "QtWebEngine" not in str(node.module or "")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            val = node.value
            assert not _FORBIDDEN_COPY_RE.search(val), f"Forbidden copy literal at L{node.lineno}: {val!r}"
            for tok in _FORBIDDEN_BRAND_LOWER:
                assert tok not in val.lower(), f"Forbidden brand literal at L{node.lineno}: {val!r}"
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "setToolTip":
            for arg in node.args:
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    compact = re.sub(r"\s+", "", arg.value)
                    assert len(compact) <= 20, f"Tooltip exceeds 20 chars at L{node.lineno}: {arg.value!r}"

    loaded_webengine = [m for m in sys.modules if "QtWebEngine" in m]
    assert loaded_webengine == []


def test_init_has_zero_network_calls_and_mount_factory(qapp: QApplication) -> None:
    client = _FakeP5Client()
    sec = DbP5VodSection(client=client)
    try:
        assert sec.has_native_surface() is False
        assert sec.section_key == "p5vod"
        assert sec.account_label.text() == "账号：未连接"
        assert sec.search_edit.placeholderText() == ""
        assert sec.search_edit.accessibleName() == "搜索专线视频"
        assert sec.page_spin.minimum() == 1
        assert sec.page_spin.maximum() == 9999
        assert sec.body_stack.indexOf(sec.skeleton) == 0
        assert sec.body_stack.indexOf(sec.card_view) == 1
        assert sec.body_stack.indexOf(sec.empty_state) == 2
        assert client.auth_calls == 0
        assert client.catalog_calls == []
        assert client.resolve_calls == []
        assert client.cover_calls == []
    finally:
        sec.shutdown()
        sec.close()
        sec.deleteLater()
        _flush_qt(qapp)

    fake_studio = QWidget()
    mounted = mount_p5vod_section(SimpleNamespace(_studio=fake_studio))
    try:
        assert isinstance(mounted, DbP5VodSection)
        assert mounted._host is fake_studio
        assert mounted.has_native_surface() is False
    finally:
        mounted.shutdown()
        mounted.close()
        mounted.deleteLater()
        fake_studio.close()
        fake_studio.deleteLater()
        _flush_qt(qapp)


def test_four_theme_contrast_and_theme_binding(qapp: QApplication, section_env) -> None:
    sec: DbP5VodSection = section_env.section
    dlg = sec.open_account_dialog()
    _flush_qt(qapp)
    assert dlg.oauth_edit.placeholderText() == ""
    assert dlg.oauth_edit.accessibleName() == "输入账号标识"

    def _extract_pair(qss: str, selector: str) -> tuple[str, str]:
        idx = qss.find(selector)
        assert idx >= 0, f"Missing selector {selector} in QSS"
        block = qss[idx : qss.find("}", idx)]
        m_bg = re.search(r"background:\s*(#[0-9a-fA-F]{6})", block)
        m_fg = re.search(r"(?<![A-Za-z-])color:\s*(#[0-9a-fA-F]{6})", block)
        return (m_bg.group(1) if m_bg else "", m_fg.group(1) if m_fg else "")

    for theme_name in STUDIO_THEMES:
        studio_theme.apply(theme_name, app=qapp)
        _flush_qt(qapp)

        qss = sec.styleSheet()
        bg_hex, text_hex = _extract_pair(qss, "QWidget#dbP5Section {")
        assert _contrast_ratio(QColor(text_hex), QColor(bg_hex)) >= 4.5, f"{theme_name} section text"

        card_bg, _ = _extract_pair(qss, "QFrame#dbP5AccountStrip {")
        _, acct_fg = _extract_pair(qss, "QLabel#dbP5AccountLabel {")
        assert _contrast_ratio(QColor(acct_fg), QColor(card_bg)) >= 4.5, f"{theme_name} account_label"

        sub_bg, sub_fg = _extract_pair(qss, 'QFrame#dbP5AccountStrip QPushButton[tier="subtle"] {')
        assert _contrast_ratio(QColor(sub_fg), QColor(sub_bg)) >= 4.5, f"{theme_name} strip subtle btn"

        au_bg, au_fg = _extract_pair(qss, "QPushButton#dbP5AutoUnlockBtn {")
        assert _contrast_ratio(QColor(au_fg), QColor(au_bg)) >= 4.5, f"{theme_name} auto_unlock unchecked"

        auc_bg, auc_fg = _extract_pair(qss, "QPushButton#dbP5AutoUnlockBtn:checked {")
        assert _contrast_ratio(QColor(auc_fg), QColor(auc_bg)) >= 4.5, f"{theme_name} auto_unlock checked"

        cmb_bg, cmb_fg = _extract_pair(qss, "QComboBox#dbP5HostCombo {")
        assert _contrast_ratio(QColor(cmb_fg), QColor(cmb_bg)) >= 4.5, f"{theme_name} host_combo"

        pri_bg, pri_fg = _extract_pair(qss, "QPushButton#dbP5SearchBtn {")
        assert _contrast_ratio(QColor(pri_fg), QColor(pri_bg)) >= 4.5, f"{theme_name} search_btn primary"

        spin_bg, spin_fg = _extract_pair(qss, "QSpinBox#dbP5PageSpin {")
        assert _contrast_ratio(QColor(spin_fg), QColor(spin_bg)) >= 4.5, f"{theme_name} page_spin"

        _, state_fg = _extract_pair(qss, "QWidget#dbP5StateLine QLabel {")
        assert _contrast_ratio(QColor(state_fg), QColor(bg_hex)) >= 4.5, f"{theme_name} state_line"

        dlg_qss = dlg.styleSheet()
        dbg, dfg = _extract_pair(dlg_qss, "QDialog#dbP5AccountDialog {")
        assert _contrast_ratio(QColor(dfg), QColor(dbg)) >= 4.5, f"{theme_name} dialog text"
        inp_bg, inp_fg = _extract_pair(dlg_qss, "QLineEdit#dbP5OauthEdit {")
        assert _contrast_ratio(QColor(inp_fg), QColor(inp_bg)) >= 4.5, f"{theme_name} dialog input"
        dpri_bg, dpri_fg = _extract_pair(dlg_qss, 'QPushButton[tier="primary"] {')
        assert _contrast_ratio(QColor(dpri_fg), QColor(dpri_bg)) >= 4.5, f"{theme_name} dialog primary"

    studio_theme.apply("obsidian", app=qapp)
    dlg.close()
    _flush_qt(qapp)


def test_compact_940x620_layout_no_overlap_or_clipping(qapp: QApplication, section_env) -> None:
    sec: DbP5VodSection = section_env.section
    sec.resize(940, 620)
    sec.on_enter()
    assert _wait_until(qapp, lambda: sec.body_stack.currentWidget() is sec.card_view)
    _flush_qt(qapp)

    bounds = sec.rect()
    rows = [
        [sec.account_label, sec.account_btn, sec.guest_btn, sec.balance_btn, sec.host_combo, sec.auto_unlock_btn],
        [sec.mode_seg, sec._search_box, sec.refresh_btn],
        [sec.pager, sec.page_spin, sec.page_jump_btn],
    ]
    for group in rows:
        rects = []
        for widget in group:
            assert widget.isVisible(), f"{widget.objectName()} should be visible at 940x620"
            tl = widget.mapTo(sec, QPoint(0, 0))
            r = widget.rect().translated(tl)
            assert r.width() > 0 and r.height() > 0
            assert bounds.contains(r), f"{widget.objectName()} rect {r} clipped outside {bounds}"
            rects.append((widget.objectName(), r))
        for i in range(len(rects)):
            for j in range(i + 1, len(rects)):
                n1, r1 = rects[i]
                n2, r2 = rects[j]
                assert not r1.intersects(r2), f"Overlap between {n1} ({r1}) and {n2} ({r2}) at 940x620"


# --------------------------------------------------------------------------- 2. Loading, Modes, Search, Paging


def test_on_enter_skeleton_to_cards_transition_and_params_query(qapp: QApplication, section_env) -> None:
    sec: DbP5VodSection = section_env.section
    client: _FakeP5Client = section_env.client

    gate = threading.Event()
    client.catalog_gate = gate
    sec.on_enter()
    assert _wait_until(qapp, lambda: client.catalog_started.is_set())
    assert sec.body_stack.currentIndex() == 0
    assert sec.body_stack.currentWidget() is sec.skeleton
    assert "正在加载" in sec.state_line.label.text()

    gate.set()
    client.catalog_gate = None
    assert _wait_until(qapp, lambda: sec.body_stack.currentWidget() is sec.card_view)
    assert sec.body_stack.currentIndex() == 1
    assert sec.card_model.rowCount() == 6
    assert sec.account_label.text() == "账号：游客_1001 · 余额 50 币"
    assert client.auth_calls == 1

    # Re-entering with explicit params["query"] filters immediately
    sec.on_enter({"query": "星空"})
    assert _wait_until(qapp, lambda: any(c["keyword"] == "星空" for c in client.catalog_calls))
    assert sec.search_edit.text() == "星空"
    assert "星空" in sec.history_bar.chip_queries()


def test_mode_switch_all_free_purchased(qapp: QApplication, section_env) -> None:
    sec: DbP5VodSection = section_env.section
    client: _FakeP5Client = section_env.client
    sec.on_enter()
    assert _wait_until(qapp, lambda: sec.body_stack.currentWidget() is sec.card_view)

    sec.mode_seg.set_current("free", emit=True)
    assert _wait_until(
        qapp,
        lambda: any(c["mode"] == "free" for c in client.catalog_calls)
        and sec.body_stack.currentWidget() is sec.card_view
        and "FREE" in sec.card_model.item_at(0).title,
    )

    sec.mode_seg.set_current("purchased", emit=True)
    assert _wait_until(
        qapp,
        lambda: any(c["mode"] == "purchased" for c in client.catalog_calls)
        and sec.body_stack.currentWidget() is sec.card_view
        and "PURCHASED" in sec.card_model.item_at(0).title,
    )

    sec.mode_seg.set_current("all", emit=True)
    assert _wait_until(
        qapp,
        lambda: client.catalog_calls[-1]["mode"] == "all"
        and sec.body_stack.currentWidget() is sec.card_view,
    )


def test_search_ephemeral_history_clear_and_page_jump(qapp: QApplication, section_env) -> None:
    sec: DbP5VodSection = section_env.section
    client: _FakeP5Client = section_env.client
    sec.on_enter()
    assert _wait_until(qapp, lambda: sec.body_stack.currentWidget() is sec.card_view)

    sec.search_edit.setText("海风")
    assert sec.clear_search_btn.isVisible()
    sec.search_btn.click()
    assert _wait_until(
        qapp,
        lambda: any(c["keyword"] == "海风" for c in client.catalog_calls)
        and sec.body_stack.currentWidget() is sec.card_view,
    )
    assert sec.history_bar.isVisible()
    assert sec.history_bar.chip_queries() == ["海风"]

    sec.page_spin.setValue(3)
    sec.page_jump_btn.click()
    assert _wait_until(
        qapp,
        lambda: any(c["page"] == 3 and c["keyword"] == "海风" for c in client.catalog_calls)
        and sec.body_stack.currentWidget() is sec.card_view
        and sec.pager.page == 3,
    )

    sec.clear_search_btn.click()
    assert sec.search_edit.text() == ""
    assert not sec.clear_search_btn.isVisible()
    assert _wait_until(
        qapp,
        lambda: client.catalog_calls[-1]["keyword"] == "" and client.catalog_calls[-1]["page"] == 1,
    )


def test_host_route_switch_and_auto_unlock_toggle(qapp: QApplication, section_env) -> None:
    sec: DbP5VodSection = section_env.section
    client: _FakeP5Client = section_env.client
    assert [sec.host_combo.itemText(i) for i in range(sec.host_combo.count())] == ["线路一", "线路二", "线路三"]
    assert sec.host_combo.itemData(1) == client.hosts[1]

    sec.on_enter()
    assert _wait_until(qapp, lambda: sec.body_stack.currentWidget() is sec.card_view)

    before_calls = len(client.catalog_calls)
    sec.host_combo.setCurrentIndex(1)
    assert client.preferred_host_calls[-1] == client.hosts[1]
    assert _wait_until(qapp, lambda: len(client.catalog_calls) > before_calls)

    assert not sec.auto_unlock_btn.isChecked()
    sec.auto_unlock_btn.click()
    assert sec.auto_unlock_btn.isChecked()
    assert client.auto_unlock_calls[-1] is True
    assert client.auto_unlock_enabled() is True


# --------------------------------------------------------------------------- 3. Accounts & Dialog


def test_random_guest_and_balance_refresh_buttons(qapp: QApplication, section_env) -> None:
    sec: DbP5VodSection = section_env.section
    client: _FakeP5Client = section_env.client
    sec.on_enter()
    assert _wait_until(qapp, lambda: sec.body_stack.currentWidget() is sec.card_view)

    sec.guest_btn.click()
    assert _wait_until(qapp, lambda: client.guest_calls == 1 and "游客_G001" in sec.account_label.text())
    assert "余额 15 币" in sec.account_label.text()

    # The guest action also fires a catalog reload (reload_catalog=True) whose
    # late completion rewrites state_line. Settle both workers and the final
    # catalog status text BEFORE the balance phase, so that write cannot race
    # the balance message under any scheduling (pre-existing async-ordering
    # flake, visible when several GUI test modules share one process).
    def _account_and_catalog_settled() -> bool:
        text = sec.state_line.label.text()
        return (
            sec._account_worker is None
            and sec._catalog_worker is None
            and text.startswith("全部片库")
        )

    assert _wait_until(qapp, _account_and_catalog_settled, timeout_s=6.0)

    client.next_refresh_coin = 95
    sec.balance_btn.click()
    assert _wait_until(qapp, lambda: client.refresh_calls >= 1 and "余额 95 币" in sec.account_label.text())
    assert _wait_until(qapp, lambda: "95" in sec.state_line.label.text(), timeout_s=6.0)


def test_account_dialog_open_switch_delete_and_zero_auto_popup(qapp: QApplication, section_env) -> None:
    sec: DbP5VodSection = section_env.section
    client: _FakeP5Client = section_env.client
    sec.on_enter()
    assert _wait_until(qapp, lambda: sec.body_stack.currentWidget() is sec.card_view)
    assert sec._account_dialog is None

    # Open strictly on user click
    sec.account_btn.click()
    _flush_qt(qapp)
    dlg = sec._account_dialog
    assert isinstance(dlg, DbP5AccountDialog)
    assert dlg.parentWidget() is sec
    assert dlg.isVisible()

    # Too-short identifier shows inline error and makes zero calls
    dlg.oauth_edit.setText("short")
    dlg.switch_btn.click()
    _flush_qt(qapp)
    assert dlg.status_lbl.isVisible()
    assert "12" in dlg.status_lbl.text()
    assert client.switch_calls == []

    # Valid identifier switches account and updates main strip
    new_ident = "9999aaaabbbbccccdddd"
    dlg.oauth_edit.setText(new_ident)
    dlg.switch_btn.click()
    assert _wait_until(qapp, lambda: new_ident in client.switch_calls and "游客_9999" in sec.account_label.text())
    assert "余额 88 币" in sec.account_label.text()

    # Delete a saved row via button inside dialog; verify 0 rogue top-level popups
    del_buttons = [b for b in dlg.findChildren(QPushButton) if b.text() == "删除"]
    assert del_buttons
    del_buttons[0].click()
    _flush_qt(qapp)
    assert len(client.remove_calls) == 1
    visible_tops = [w for w in QApplication.topLevelWidgets() if w.isVisible()]
    assert all(w in (sec, dlg) for w in visible_tops)


# --------------------------------------------------------------------------- 4. Covers & Online Streaming Playback


def test_picture_queue_cover_rendering(qapp: QApplication, section_env) -> None:
    sec: DbP5VodSection = section_env.section
    client: _FakeP5Client = section_env.client
    sec.on_enter()
    assert _wait_until(qapp, lambda: sec.body_stack.currentWidget() is sec.card_view)

    first_cover = sec.card_model.item_at(0).cover_url
    assert _wait_until(
        qapp,
        lambda: sec.card_model.cover_image(first_cover) is not None and sec.covers.used() > 0,
    )
    img = sec.card_model.cover_image(first_cover)
    assert img is not None and not img.isNull()
    assert first_cover in client.cover_calls


def test_single_click_hls_handoff_full_stream(qapp: QApplication, section_env) -> None:
    sec: DbP5VodSection = section_env.section
    client: _FakeP5Client = section_env.client
    played: list[dict[str, Any]] = section_env.played
    client.resolve_mode = "full"

    sec.on_enter()
    assert _wait_until(qapp, lambda: sec.body_stack.currentWidget() is sec.card_view)

    idx0 = sec.card_model.index(0, 0)
    sec.card_view.clicked.emit(idx0)
    assert sec.state_line.label.text() == "正在解析播放地址…"

    assert _wait_until(
        qapp,
        lambda: len(played) == 1 and sec.state_line.label.text() == "正在播放完整版",
    )
    entry = played[0]
    assert entry["item"].video_id == sec.card_model.item_at(0).video_id
    assert entry["stream"].is_hls is True
    assert entry["stream"].url.endswith(".m3u8")
    assert len(entry["queue"]) == 6


def test_single_click_hls_handoff_unlocked_stream_updates_balance(qapp: QApplication, section_env) -> None:
    sec: DbP5VodSection = section_env.section
    client: _FakeP5Client = section_env.client
    played: list[dict[str, Any]] = section_env.played
    client.resolve_mode = "unlocked"

    sec.on_enter()
    assert _wait_until(qapp, lambda: sec.body_stack.currentWidget() is sec.card_view)
    assert "余额 50 币" in sec.account_label.text()

    sec.auto_unlock_btn.setChecked(True)
    sec.card_view.clicked.emit(sec.card_model.index(0, 0))
    assert _wait_until(
        qapp,
        lambda: len(played) == 1
        and sec.state_line.label.text() == "已解锁并播放完整版"
        and "余额 40 币" in sec.account_label.text(),
    )
    assert client.resolve_calls[-1]["allow_auto_unlock"] is True


def test_single_click_hls_handoff_preview_stream(qapp: QApplication, section_env) -> None:
    sec: DbP5VodSection = section_env.section
    client: _FakeP5Client = section_env.client
    played: list[dict[str, Any]] = section_env.played
    client.resolve_mode = "preview"

    sec.on_enter()
    assert _wait_until(qapp, lambda: sec.body_stack.currentWidget() is sec.card_view)

    sec.auto_unlock_btn.setChecked(False)
    sec.card_view.clicked.emit(sec.card_model.index(1, 0))
    assert _wait_until(
        qapp,
        lambda: len(played) == 1
        and sec.state_line.label.text() == "正在播放试看片段（未解锁完整版）",
    )
    assert client.resolve_calls[-1]["allow_auto_unlock"] is False
    assert "/preview/" in played[0]["stream"].url


def test_player_bridge_resolve_item_requested_plays_next_queue_item(qapp: QApplication, section_env) -> None:
    sec: DbP5VodSection = section_env.section
    bridge: VhubPlayerBridge = section_env.bridge
    played: list[dict[str, Any]] = section_env.played

    sec.on_enter()
    assert _wait_until(qapp, lambda: sec.body_stack.currentWidget() is sec.card_view)

    second_item = sec.card_model.item_at(2)
    bridge.resolve_item_requested.emit(second_item)
    assert _wait_until(qapp, lambda: len(played) == 1 and played[0]["item"].video_id == second_item.video_id)
    assert sec.state_line.label.text() == "正在播放完整版"


# --------------------------------------------------------------------------- 5. Empty / Error / Lifecycle / Zero Rogue Popups


def test_empty_state_and_error_retry_recovery(qapp: QApplication, section_env) -> None:
    sec: DbP5VodSection = section_env.section
    client: _FakeP5Client = section_env.client
    client.catalog_error = "上游线路暂时不可用"

    sec.on_enter()
    assert _wait_until(qapp, lambda: sec.body_stack.currentIndex() == 2)
    assert sec.body_stack.currentWidget() is sec.empty_state
    assert sec.state_line.button.isVisible()
    assert sec._account_dialog is None

    # Recover via EmptyState retry button
    client.catalog_error = ""
    assert sec.empty_state.action_btn is not None
    sec.empty_state.action_btn.click()
    assert _wait_until(qapp, lambda: sec.body_stack.currentWidget() is sec.card_view and sec.card_model.rowCount() == 6)

    # 0-result search -> Page 2 with clear filter CTA
    sec.search_edit.setText("__empty__")
    sec.search_btn.click()
    assert _wait_until(qapp, lambda: sec.body_stack.currentWidget() is sec.empty_state)
    assert sec.empty_state.action_btn.text() == "清除筛选"
    sec.empty_state.action_btn.click()
    assert _wait_until(
        qapp,
        lambda: sec.body_stack.currentWidget() is sec.card_view
        and sec.search_edit.text() == ""
        and sec.card_model.rowCount() == 6,
    )


def test_on_leave_cancels_inflight_and_resumes_interrupted_query(qapp: QApplication, section_env) -> None:
    sec: DbP5VodSection = section_env.section
    client: _FakeP5Client = section_env.client
    bridge_events: list[str] = section_env.bridge_events

    gate = threading.Event()
    client.catalog_gate = gate
    sec.on_enter({"query": "深海"})
    assert _wait_until(qapp, lambda: client.catalog_started.is_set())

    dlg = sec.open_account_dialog()
    assert dlg.isVisible()

    sec.on_leave()
    _flush_qt(qapp)
    assert sec._catalog_worker is None
    assert sec._interrupted_query == ("all", "深海", 1)
    assert "stop_and_close" in bridge_events
    assert not dlg.isVisible()

    # Release gate and re-enter -> interrupted query resumes automatically
    gate.set()
    client.catalog_gate = None
    sec.on_enter()
    assert _wait_until(
        qapp,
        lambda: sec.body_stack.currentWidget() is sec.card_view
        and any(c["keyword"] == "深海" for c in client.catalog_calls[1:]),
    )


def test_shutdown_cleanup_and_zero_rogue_top_level_popups(qapp: QApplication, monkeypatch: pytest.MonkeyPatch) -> None:
    client = _FakeP5Client()
    bridge, _played, bridge_events = _make_intercepted_bridge(monkeypatch)
    sec = DbP5VodSection(client=client, player_bridge=bridge)
    sec.resize(1024, 680)
    sec.show()
    _flush_qt(qapp)

    sec.on_enter()
    assert _wait_until(qapp, lambda: sec.body_stack.currentWidget() is sec.card_view)

    dlg = sec.open_account_dialog()
    assert dlg.isVisible()

    sec.shutdown()
    sec.shutdown()  # idempotent
    sec.close()
    _flush_qt(qapp)

    assert sec._db_section_shut is True
    assert sec._catalog_worker is None
    assert sec._account_worker is None
    assert sec._account_dialog is None
    assert sec.covers._closed is True
    assert "shutdown" in bridge_events
    import shiboken6

    assert not shiboken6.isValid(dlg) or not dlg.isVisible()

    sec.deleteLater()
    _flush_qt(qapp)
    rogue_visible = [w for w in QApplication.topLevelWidgets() if w.isVisible()]
    assert rogue_visible == [], f"Unexpected visible top-level popups: {rogue_visible!r}"


def test_section_filters_trial_badge_items_defense_in_depth(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _FakeP5Client()

    def _mixed_fetch_catalog(*, mode="all", keyword="", page=1, page_size=48, stop=None):
        del keyword, stop
        client.catalog_calls.append({"mode": mode, "page": page, "page_size": page_size})
        mixed_items = (
            VhubVideoItem(
                site_key="p5vod",
                video_id="trial-1",
                title="SSIS-699 仅试看条目",
                url="https://route1.example.test/video/trial-1",
                cover_url="https://img.example.test/t1.png",
                duration="17:39",
                badge="试看",
            ),
            VhubVideoItem(
                site_key="p5vod",
                video_id="free-2",
                title="STARS-002 免费正片",
                url="https://route1.example.test/video/free-2",
                cover_url="https://img.example.test/f2.png",
                duration="45:00",
                badge="免费",
            ),
            VhubVideoItem(
                site_key="p5vod",
                video_id="coin-3",
                title="SONE-003 金币正片",
                url="https://route1.example.test/video/coin-3",
                cover_url="https://img.example.test/c3.png",
                duration="1:06:36",
                badge="68币",
            ),
            VhubVideoItem(
                site_key="p5vod",
                video_id="owned-4",
                title="PRED-004 已购正片",
                url="https://route1.example.test/video/owned-4",
                cover_url="https://img.example.test/o4.png",
                duration="55:12",
                badge="已购",
            ),
        )
        return (
            VhubCatalogPage(site_key="p5vod", items=mixed_items, page=page, has_next=False),
            1,
            len(mixed_items),
        )

    monkeypatch.setattr(client, "fetch_catalog", _mixed_fetch_catalog)
    bridge, _played, _events = _make_intercepted_bridge(monkeypatch)
    sec = DbP5VodSection(client=client, player_bridge=bridge)
    sec.resize(1060, 680)
    sec.show()
    try:
        sec.on_enter()
        assert _wait_until(qapp, lambda: sec.body_stack.currentWidget() is sec.card_view)
        shown = list(sec.card_model.items())
        assert [it.video_id for it in shown] == ["free-2", "coin-3", "owned-4"]
        assert [it.badge for it in shown] == ["免费", "68币", "已购"]
        assert all(it.badge != "试看" for it in shown)
        assert client.catalog_calls[-1]["page_size"] == 48
    finally:
        sec.shutdown()
        sec.close()
        sec.deleteLater()
        _flush_qt(qapp)


def test_infinite_scroll_scrollbar_threshold_appends_pages_dedups_and_filters_trial(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _FakeP5Client()

    def _paged_fetch(*, mode="all", keyword="", page=1, page_size=48, stop=None):
        del keyword, stop
        client.catalog_calls.append({"mode": mode, "page": page, "page_size": page_size})
        if page == 1:
            items = tuple(
                VhubVideoItem(
                    site_key="p5vod",
                    video_id=f"p1-{i}",
                    title=f"第一页正片 #{i + 1}",
                    url=f"https://route1.example.test/video/p1-{i}",
                    cover_url=f"https://img.example.test/p1_{i}.png",
                    duration="20:00",
                    badge="68币",
                )
                for i in range(12)
            )
            return VhubCatalogPage(site_key="p5vod", items=items, page=1, has_next=True), 2, 24
        if page == 2:
            items = (
                # Duplicate of page 1 item -> must be deduped
                VhubVideoItem(
                    site_key="p5vod",
                    video_id="p1-0",
                    title="重复条目",
                    url="https://route1.example.test/video/p1-0",
                    cover_url="https://img.example.test/p1_0.png",
                    duration="20:00",
                    badge="68币",
                ),
                # Trial item -> must be filtered out
                VhubVideoItem(
                    site_key="p5vod",
                    video_id="p2-trial",
                    title="试看条目",
                    url="https://route1.example.test/video/p2-trial",
                    cover_url="https://img.example.test/p2_trial.png",
                    duration="15:00",
                    badge="试看",
                ),
                *[
                    VhubVideoItem(
                        site_key="p5vod",
                        video_id=f"p2-{i}",
                        title=f"第二页正片 #{i + 1}",
                        url=f"https://route1.example.test/video/p2-{i}",
                        cover_url=f"https://img.example.test/p2_{i}.png",
                        duration="25:00",
                        badge="免费" if i % 2 == 0 else "58币",
                    )
                    for i in range(6)
                ],
            )
            return VhubCatalogPage(site_key="p5vod", items=items, page=2, has_next=False), 2, 18
        return VhubCatalogPage(site_key="p5vod", items=(), page=page, has_next=False), 2, 18

    monkeypatch.setattr(client, "fetch_catalog", _paged_fetch)
    bridge, _played, _events = _make_intercepted_bridge(monkeypatch)
    sec = DbP5VodSection(client=client, player_bridge=bridge)
    sec.resize(640, 380)
    sec.show()
    try:
        sec.on_enter()
        assert _wait_until(qapp, lambda: sec.body_stack.currentWidget() is sec.card_view and sec.card_model.rowCount() == 12)
        _flush_qt(qapp)

        sb = sec.card_view.verticalScrollBar()
        assert sb.maximum() > 0, "Expected vertical overflow for 12 cards in 640x380 view"
        target_scroll = max(1, int(sb.maximum() * 0.85))
        sb.setValue(target_scroll)
        # Must remain on card_view (no skeleton flash) while appending page 2
        assert sec.body_stack.currentWidget() is sec.card_view
        assert _wait_until(qapp, lambda: sec.card_model.rowCount() == 18 and sec._append_worker is None)

        shown = sec.card_model.items()
        assert len(shown) == 18
        assert all(it.badge != "试看" for it in shown)
        assert len({it.video_id for it in shown}) == 18
        assert sec._page == 2
        assert sec.pager.page == 2
        assert sec._has_next is False
        assert sb.value() > 0
        assert "已加载全部 18 条" in sec.state_line.label.text()

        # Scrolling to the very bottom after has_next=False triggers zero extra fetches
        calls_at_end = len(client.catalog_calls)
        sb.setValue(sb.maximum())
        _flush_qt(qapp)
        assert len(client.catalog_calls) == calls_at_end
    finally:
        sec.shutdown()
        sec.close()
        sec.deleteLater()
        _flush_qt(qapp)


def test_infinite_scroll_underfilled_viewport_wheel_pull_and_error_preserves_cards(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from PySide6.QtCore import QPointF, Qt
    from PySide6.QtGui import QWheelEvent

    client = _FakeP5Client()
    fail_page_3 = {"enabled": True}
    page_gate: dict[str, threading.Event | None] = {"ev": None}
    page_started = threading.Event()

    def _fetch(*, mode="all", keyword="", page=1, page_size=48, stop=None):
        del keyword
        client.catalog_calls.append({"mode": mode, "page": page, "page_size": page_size})
        if mode == "all" and page == 4:
            page_started.set()
            ev = page_gate["ev"]
            if ev is not None:
                while not ev.wait(0.02):
                    if callable(stop) and stop():
                        return VhubCatalogPage(site_key="p5vod", items=(), page=page, has_next=False), 4, 16
        if mode == "all" and page == 3 and fail_page_3["enabled"]:
            raise RuntimeError("模拟网络抖动")
        items = tuple(
            VhubVideoItem(
                site_key="p5vod",
                video_id=f"{mode}-p{page}-{i}",
                title=f"{mode.upper()} 第{page}页 #{i + 1}",
                url=f"https://route1.example.test/video/{mode}-p{page}-{i}",
                cover_url=f"https://img.example.test/{mode}_{page}_{i}.png",
                duration="18:00",
                badge="免费" if mode == "free" else "58币",
            )
            for i in range(4)
        )
        return VhubCatalogPage(site_key="p5vod", items=items, page=page, has_next=(page < 4)), 4, 16

    monkeypatch.setattr(client, "fetch_catalog", _fetch)
    bridge, _played, _events = _make_intercepted_bridge(monkeypatch)
    sec = DbP5VodSection(client=client, player_bridge=bridge)
    sec.resize(1360, 900)
    sec.show()
    try:
        sec.on_enter()
        assert _wait_until(qapp, lambda: sec.body_stack.currentWidget() is sec.card_view and sec.card_model.rowCount() == 4)
        _flush_qt(qapp)

        # Even when viewport is underfilled (maximum == 0), downward wheel pull loads page 2
        sb = sec.card_view.verticalScrollBar()
        assert sb.maximum() == 0
        pos = QPointF(sec.card_view.viewport().rect().center())
        gpos = QPointF(sec.card_view.viewport().mapToGlobal(sec.card_view.viewport().rect().center()))
        wheel_down = QWheelEvent(
            pos,
            gpos,
            QPoint(0, 0),
            QPoint(0, -120),
            Qt.NoButton,
            Qt.NoModifier,
            Qt.NoScrollPhase,
            False,
        )
        QApplication.sendEvent(sec.card_view.viewport(), wheel_down)
        assert _wait_until(qapp, lambda: sec.card_model.rowCount() == 8 and sec._append_worker is None)
        assert sec._page == 2

        # Page 3 append failure preserves already-loaded 8 cards and offers inline retry
        wheel_down2 = QWheelEvent(
            pos,
            gpos,
            QPoint(0, 0),
            QPoint(0, -120),
            Qt.NoButton,
            Qt.NoModifier,
            Qt.NoScrollPhase,
            False,
        )
        QApplication.sendEvent(sec.card_view.viewport(), wheel_down2)
        assert _wait_until(qapp, lambda: sec._append_worker is None and "加载下一页失败" in sec.state_line.label.text())
        assert sec.body_stack.currentWidget() is sec.card_view
        assert sec.card_model.rowCount() == 8
        assert sec.state_line.button.isVisible()

        # Retry recovers page 3 smoothly (8 -> 12)
        fail_page_3["enabled"] = False
        sec.state_line.button.click()
        assert _wait_until(qapp, lambda: sec.card_model.rowCount() == 12 and sec._append_worker is None)
        assert sec._page == 3

        # Switching mode while page 4 append is in flight cancels stale append without leaking cards
        gate = threading.Event()
        page_gate["ev"] = gate
        wheel_down3 = QWheelEvent(
            pos,
            gpos,
            QPoint(0, 0),
            QPoint(0, -120),
            Qt.NoButton,
            Qt.NoModifier,
            Qt.NoScrollPhase,
            False,
        )
        QApplication.sendEvent(sec.card_view.viewport(), wheel_down3)
        assert _wait_until(qapp, lambda: page_started.is_set())
        sec.mode_seg.set_current("free", emit=True)
        gate.set()
        assert _wait_until(
            qapp,
            lambda: sec._catalog_worker is None
            and sec._append_worker is None
            and sec.card_model.rowCount() == 4
            and all(it.video_id.startswith("free-") for it in sec.card_model.items()),
        )
    finally:
        sec.shutdown()
        sec.close()
        sec.deleteLater()
        _flush_qt(qapp)
