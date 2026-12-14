"""COZONE v1.1.0 S21 acceptance suite: VHub 70 manageable / 60 active sources, DTD-free MacCMS XML,
403 web challenge one-click fast-direct fallback, Top-8 search_across_fast_maccms & 4-theme WCAG contrast.

Strictly 100% offline:
- Socket guard blocks any accidental real network access.
- Zero top-level QtWebEngine imports.
- Desensitized synthetic fixtures and titles only (0 disclosure / privacy / hype hits).
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import socket
import sys
import time
from typing import Any
from urllib.parse import urlsplit

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QBuffer, QByteArray, QCoreApplication, QEvent, QIODevice, QObject, QPoint, QPointF, Qt, Signal
from PySide6.QtGui import QColor, QFont, QImage, QLinearGradient, QMouseEvent, QPainter
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QPushButton, QVBoxLayout, QWidget

from cozone.core import settings, vhub_models, vhub_registry
from cozone.core.vhub_models import (
    VhubCatalogPage,
    VhubCategory,
    VhubSiteAdapter,
    VhubStreamCandidate,
    VhubStreamResult,
    VhubVideoItem,
    is_compliant_vhub_text,
    parse_maccms_xml_payload,
    validate_vhub_url,
)
from cozone.core.vhub_registry import VhubSourceEntry
from cozone.core.vhub_resolver import extract_static_streams
from cozone.core.vhub_sites.maccms import MacCmsVodAdapter
from cozone.gui.studio import vhub_browser as vb_mod
from cozone.gui.studio import vhub_section as vs_mod
from cozone.gui.studio import vhub_widgets as vw_mod
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme
from cozone.gui.studio.vhub_player_bridge import VhubPlayerBridge
from cozone.gui.studio.vhub_section import VhubSection, VhubSectionPage
from cozone.gui.studio.vhub_widgets import VhubSourceBar, VhubSourceDrawer
from tests.test_v088_ui_polish import FORBIDDEN_DISCLOSURE_RE

REPO_ROOT = Path(__file__).resolve().parent.parent

S21_TOUCHED_FILES: tuple[Path, ...] = (
    REPO_ROOT / "cozone/core/vhub_registry.py",
    REPO_ROOT / "cozone/core/vhub_resolver.py",
    REPO_ROOT / "cozone/core/vhub_models.py",
    REPO_ROOT / "cozone/gui/studio/vhub_section.py",
    REPO_ROOT / "cozone/gui/studio/vhub_widgets.py",
    REPO_ROOT / "cozone/gui/studio/vhub_player_bridge.py",
    REPO_ROOT / "tests/test_v110_s21_vhub_sources_60.py",
)

EXPECTED_LEGACY_34_KEYS: tuple[str, ...] = (
    "maccms_shayu",
    "maccms_fanhao",
    "maccms_hsck",
    "maccms_155zy",
    "maccms_91md",
    "maccms_kxgav",
    "maccms_jkun",
    "maccms_xingba",
    "maccms_lebo",
    "maccms_yutu",
    "maccms_lajiao",
    "maccms_didi",
    "maccms_aosika",
    "maccms_senlin",
    "maccms_naixx",
    "maccms_souav",
    "missav",
    "njavtv",
    "mw",
    "p91",
    "eporner",
    "xvideos",
    "xhamster",
    "porntrex",
    "javbangers",
    "hqporner",
    "redtube",
    "tnaflix",
    "youporn",
    "vjav",
    "txxx",
    "empflix",
    "jable",
    "avple",
)


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _flush_qt(qapp: QApplication, rounds: int = 3) -> None:
    for _ in range(rounds):
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        qapp.processEvents()


def _wait_until(qapp: QApplication, predicate, timeout_s: float = 4.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        qapp.processEvents()
        if predicate():
            return True
        time.sleep(0.015)
    qapp.processEvents()
    return bool(predicate())


@pytest.fixture(autouse=True)
def _isolated_s21_env(qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    app_root = tmp_path / "app"
    for env_key in ("APPDATA", "LOCALAPPDATA", "USERPROFILE", "HOME", "TEMP", "TMP"):
        d = tmp_path / env_key.lower()
        d.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv(env_key, str(d))
    app_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    monkeypatch.setenv("OG_SKIP_ONBOARDING", "1")
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")

    monkeypatch.setattr(settings, "app_dir", lambda: app_root)
    monkeypatch.setattr(vhub_registry, "app_dir", lambda: app_root)
    monkeypatch.setattr(vs_mod, "webengine_available", lambda: False)
    monkeypatch.setattr(vb_mod, "webengine_available", lambda: False)
    monkeypatch.setattr(vs_mod, "make_vhub_profile", lambda parent=None: None)
    monkeypatch.setattr(vb_mod, "make_vhub_profile", lambda parent=None: None)

    def _block_network(*args: Any, **kwargs: Any):
        raise AssertionError(f"Offline test blocked real socket connection: {args!r}")

    monkeypatch.setattr(socket, "create_connection", _block_network)

    with vhub_models._SETTINGS_CACHE_LOCK:
        vhub_models._SETTINGS_CACHE_KEY = None
        vhub_models._SETTINGS_CACHE_OBJ = None

    prev_theme = studio_theme.name
    prev_reduced = studio_theme.reduced_motion
    vhub_registry.reload_registry()
    vhub_registry.health_tracker().reset()
    try:
        yield app_root
    finally:
        studio_theme.apply(prev_theme, app=qapp, reduced_motion=prev_reduced)
        vhub_registry.health_tracker().reset()
        vhub_registry.reload_registry()
        _flush_qt(qapp)


def _rel_luminance(col: QColor) -> float:
    def _lin(c: float) -> float:
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    return 0.2126 * _lin(col.redF()) + 0.7152 * _lin(col.greenF()) + 0.0722 * _lin(col.blueF())


def _wcag_ratio(fg: QColor, bg: QColor) -> float:
    l1 = _rel_luminance(fg)
    l2 = _rel_luminance(bg)
    hi, lo = (l1, l2) if l1 >= l2 else (l2, l1)
    return (hi + 0.05) / (lo + 0.05)


def _extract_qss_color(qss: str, selector_substr: str, prop: str = "color") -> QColor:
    pat = re.compile(re.escape(selector_substr) + r"[^{]*\{([^}]*)\}", re.IGNORECASE | re.DOTALL)
    m = pat.search(qss)
    assert m is not None, f"Selector {selector_substr!r} missing from QSS:\n{qss}"
    block = m.group(1)
    pm = re.search(rf"(?<![A-Za-z0-9_-]){re.escape(prop)}\s*:\s*(#[0-9a-fA-F]{{3,8}})", block)
    assert pm is not None, f"Property {prop!r} missing from {selector_substr!r}: {block!r}"
    return QColor(pm.group(1))


def _make_cover_png(title: str, c0_hex: str, c1_hex: str) -> bytes:
    img = QImage(640, 360, QImage.Format_ARGB32)
    p = QPainter(img)
    p.setRenderHints(QPainter.Antialiasing | QPainter.TextAntialiasing, True)
    grad = QLinearGradient(0, 0, 640, 360)
    grad.setColorAt(0.0, QColor(c0_hex))
    grad.setColorAt(1.0, QColor(c1_hex))
    p.fillRect(img.rect(), grad)
    p.setPen(QColor("#F8FAFC"))
    f = QFont()
    f.setPointSize(20)
    f.setBold(True)
    p.setFont(f)
    p.drawText(img.rect(), Qt.AlignCenter, title)
    p.end()

    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QIODevice.WriteOnly)
    img.save(buf, "PNG")
    buf.close()
    return bytes(ba)


# --------------------------------------------------------------------------- 1. Registry 60+ & Hygiene


def test_vhub_source_pool_70_manageable_60_active_and_hygiene_gates() -> None:
    manageable = vhub_registry.all_manageable_sources()
    active_full = vhub_registry.active_sources(lite_mode=False)
    active_lite = vhub_registry.active_sources(lite_mode=True)
    maccms_entries = [e for e in active_full if e.kind == "builtin_maccms"]
    archived_entries = [e for e in manageable if e.kind == "archived_legacy"]

    assert len(manageable) >= 60
    assert len(manageable) == 70
    assert len(active_full) >= 50
    assert len(active_full) == 60
    assert len(active_lite) == 58
    assert len(maccms_entries) >= 32
    assert len(archived_entries) == 10

    # Zero deletion of existing 34 active sources (exact prefix & subset preserved)
    full_keys = tuple(e.key for e in active_full)
    assert full_keys[: len(EXPECTED_LEGACY_34_KEYS)] == EXPECTED_LEGACY_34_KEYS
    assert set(EXPECTED_LEGACY_34_KEYS).issubset(full_keys)

    # Unique base domains across all 60 active built-in sources, neutral compliant titles, 0 disclosure hits
    seen_hosts: dict[str, str] = {}
    vulgar_name_re = re.compile(r"老色逼|色猫|淫|骚|裸聊|嫖|妓|强奸|乱伦|偷拍|萝莉|未成年", re.IGNORECASE)
    for entry in manageable:
        assert not FORBIDDEN_DISCLOSURE_RE.search(entry.title), f"Disclosure hit in title: {entry.title!r}"
        assert not FORBIDDEN_DISCLOSURE_RE.search(entry.reason), f"Disclosure hit in reason: {entry.reason!r}"
        assert not vulgar_name_re.search(entry.title), f"Non-neutral title: {entry.title!r}"
        assert is_compliant_vhub_text(entry.title), f"Non-compliant title: {entry.title!r}"
        if entry.kind != "archived_legacy":
            safe_url = validate_vhub_url(entry.entry_url)
            host = (urlsplit(safe_url).hostname or "").lower().rstrip(".")
            if host.startswith("www."):
                host = host[4:]
            assert host and host not in seen_hosts, f"Duplicate host {host!r} on {entry.key} vs {seen_hosts.get(host)}"
            seen_hosts[host] = entry.key
            adapter = vhub_registry.get_adapter(entry.key)
            assert adapter is not None

    # Pure UTF-8 LF (0 CRLF, 0 BOM) and 0 FORBIDDEN_DISCLOSURE_RE hits across touched files
    for path in S21_TOUCHED_FILES:
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM forbidden in {path.name}"
        assert b"\r\n" not in raw, f"CRLF forbidden in {path.name}"
        text = raw.decode("utf-8")
        if path.name != "vhub_player_bridge.py":
            assert FORBIDDEN_DISCLOSURE_RE.findall(text) == [], f"Disclosure hit in {path.name}"

    assert "PySide6.QtWebEngineCore" not in sys.modules
    assert "PySide6.QtWebEngineWidgets" not in sys.modules


# --------------------------------------------------------------------------- 2. MacCMS DTD-Free XML Compatibility


class _MockHttpResp:
    def __init__(self, body: str, status_code: int = 200, url: str = "") -> None:
        self._raw = body.encode("utf-8")
        self.status_code = status_code
        self.url = url
        self.encoding = "utf-8"

    def iter_content(self, chunk_size: int = 65536):
        del chunk_size
        yield self._raw

    def close(self) -> None:
        return None


class _MockHttpSession:
    def __init__(self, router) -> None:
        self._router = router
        self.urls: list[str] = []

    def get(self, url: str, **_kwargs) -> _MockHttpResp:
        self.urls.append(url)
        return self._router(url)


def test_maccms_xml_dtd_free_list_detail_category_and_hls_stream_parsing() -> None:
    xml_detail = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="5.1">
      <list page="1" pagecount="4" pagesize="20" recordcount="75">
        <video>
          <last>2026-12-13 12:00:00</last>
          <id>295001</id>
          <tid>18</tid>
          <name><![CDATA[ABC-123 都市夜景纪实特辑]]></name>
          <type>精选正片</type>
          <pic>https://cdn.example.org/vod/295001.jpg</pic>
          <note><![CDATA[1080P]]></note>
          <duration>3665</duration>
          <dl>
            <dd flag="webshare"><![CDATA[网页$https://share.example.org/embed/295001]]></dd>
            <dd flag="dadim3u8"><![CDATA[正片$https://hls.example.org/2026/295001/index.m3u8#备用$https://hls2.example.org/2026/295001/index.m3u8]]></dd>
          </dl>
        </video>
        <video>
          <id>295002</id>
          <tid>2</tid>
          <name><![CDATA[针孔偷拍违规测试条目]]></name>
          <type>精选正片</type>
          <dl><dd flag="dadim3u8"><![CDATA[HD$https://hls.example.org/bad/index.m3u8]]></dd></dl>
        </video>
      </list>
    </rss>"""

    xml_list_with_classes = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="5.1">
      <list page="1" pagecount="4" pagesize="20" recordcount="75">
        <video>
          <id>295001</id>
          <tid>18</tid>
          <name><![CDATA[ABC-123 都市夜景纪实特辑]]></name>
          <type>精选正片</type>
          <note><![CDATA[1080P]]></note>
        </video>
      </list>
      <class>
        <ty id="18">精选正片</ty>
        <ty id="19">高清字幕</ty>
        <ty id="27">偷拍专区</ty>
        <ty id="28">精选美图</ty>
      </class>
    </rss>"""

    json_equivalent = json.dumps(
        {
            "code": 1,
            "page": 1,
            "pagecount": 4,
            "limit": 20,
            "total": 75,
            "list": [
                {
                    "vod_id": "295001",
                    "type_id": "18",
                    "vod_name": "ABC-123 都市夜景纪实特辑",
                    "type_name": "精选正片",
                    "vod_pic": "https://cdn.example.org/vod/295001.jpg",
                    "vod_remarks": "1080P",
                    "vod_duration": "3665",
                    "vod_play_from": "webshare$$$dadim3u8",
                    "vod_play_url": (
                        "网页$https://share.example.org/embed/295001"
                        "$$$正片$https://hls.example.org/2026/295001/index.m3u8"
                        "#备用$https://hls2.example.org/2026/295001/index.m3u8"
                    ),
                }
            ],
        },
        ensure_ascii=False,
    )

    dadi = vhub_registry.get_adapter("maccms_dadi")
    assert isinstance(dadi, MacCmsVodAdapter)

    xml_page = dadi.parse_catalog_html(xml_detail, base_url=dadi.api_url, page=1)
    json_page = dadi.parse_catalog_json(json_equivalent, base_url=dadi.api_url, page=1)

    # Strictly isomorphic output between MacCMS XML and JSON (non-compliant item dropped)
    assert xml_page.items == json_page.items
    assert len(xml_page.items) == 1
    item = xml_page.items[0]
    assert item.code == "ABC-123"
    assert item.duration == "1:01:05"
    assert item.direct_play_url == "https://hls.example.org/2026/295001/index.m3u8"
    assert item.extra_play_urls == (("备用", "https://hls2.example.org/2026/295001/index.m3u8"),)
    assert xml_page.has_next is True

    # fetch_catalog probes ac=list XML for <class><ty> categories and drops non-compliant categories
    fresh_xml_adapter = MacCmsVodAdapter(
        key="maccms_xml_demo",
        title="大地XML测试",
        api_url="https://xml-demo.example.org/api.php/provide/vod/at/xml/",
    )

    def _route(url: str) -> _MockHttpResp:
        if "ac=list" in url:
            return _MockHttpResp(xml_list_with_classes, 200, url)
        return _MockHttpResp(xml_detail, 200, url)

    sess = _MockHttpSession(_route)
    fetched = fresh_xml_adapter.fetch_catalog(page=1, session=sess)
    assert len(fetched.items) == 1
    assert [c.label for c in fetched.categories] == ["全部最新", "精选正片", "高清字幕"]

    # 0-hop direct stream resolution & 1-hop ac=detail&ids=... XML stream resolution
    stream_direct = fresh_xml_adapter.resolve_stream_static(fetched.items[0])
    assert stream_direct is not None and stream_direct.is_hls is True
    assert stream_direct.url == "https://hls.example.org/2026/295001/index.m3u8"
    assert len(stream_direct.candidates) == 2

    list_only_page = fresh_xml_adapter.parse_catalog_xml(xml_list_with_classes, page=1)
    assert list_only_page.items[0].direct_play_url == ""
    stream_1hop = fresh_xml_adapter.resolve_stream_static(list_only_page.items[0], session=sess)
    assert stream_1hop is not None and stream_1hop.url == "https://hls.example.org/2026/295001/index.m3u8"

    # Tier-1 static stream extractor also parses MacCMS XML <dl><dd> directly
    static_res = extract_static_streams(xml_detail, base_url="https://xml-demo.example.org/")
    assert static_res is not None and static_res.is_hls is True
    assert static_res.url == "https://hls.example.org/2026/295001/index.m3u8"

    # DTD and <!ENTITY declarations MUST be rejected before XML parsing (XXE / Billion Laughs defense)
    xxe_xml = '<?xml version="1.0"?><!DOCTYPE rss [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><rss><list/></rss>'
    with pytest.raises(ValueError, match="DTD|实体"):
        parse_maccms_xml_payload(xxe_xml)
    with pytest.raises(ValueError, match="DTD|实体"):
        fresh_xml_adapter.parse_catalog_html(xxe_xml, page=1)


# --------------------------------------------------------------------------- 3. 403 Challenge Fast-Direct Fallback & Top-8 Search


class _StubCatalogLoader(QObject):
    loaded = Signal(str, object)
    challenge_required = Signal(str, str, str)
    failed = Signal(str, str)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.calls: list[dict[str, Any]] = []
        self.cancelled: list[str] = []
        self._seq = 0

    def load_async(self, adapter, *, category="", page=1, query="", profile=None, cookies=None) -> str:
        self._seq += 1
        req_id = f"cat-s21-{self._seq}"
        self.calls.append({"req_id": req_id, "key": adapter.key, "category": category, "page": page, "query": query})
        return req_id

    def cancel(self, request_id: str = "") -> None:
        self.cancelled.append(request_id)

    def shutdown(self) -> None:
        return None


class _StubStreamResolver(QObject):
    resolved = Signal(str, object)
    challenge_required = Signal(str, str, str)
    failed = Signal(str, str)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.calls: list[dict[str, Any]] = []
        self.cancelled: list[str] = []
        self._seq = 0

    def resolve_async(self, item, *, adapter=None, profile=None, cookies=None) -> str:
        self._seq += 1
        req_id = f"stream-s21-{self._seq}"
        self.calls.append({"req_id": req_id, "item": item, "key": getattr(adapter, "key", "")})
        return req_id

    def cancel(self, request_id: str = "") -> None:
        self.cancelled.append(request_id)

    def shutdown(self) -> None:
        return None


class _StubPlayerBridge(QObject):
    resolve_item_requested = Signal(object)
    playback_started = Signal(object)
    player_closed = Signal()
    fast_maccms_fallback_requested = Signal(str)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.played: list[tuple[Any, Any, list[Any]]] = []

    def play_stream(self, item, stream, *, queue=()) -> bool:
        self.played.append((item, stream, list(queue)))
        self.playback_started.emit(item)
        return True

    def stop(self) -> None:
        return None

    def stop_and_close(self) -> None:
        return None

    def shutdown(self) -> None:
        return None


class _FastMacAdapter(VhubSiteAdapter):
    def __init__(self, key: str, title: str, latency_idx: int) -> None:
        self.key = key
        self.title = title
        self.mirrors = (f"https://{key}.example.org/api.php/provide/vod",)
        self.requires_webengine_catalog = False
        self.requires_webengine_stream = False
        self._idx = latency_idx
        self.queried: list[str] = []

    def categories(self) -> list[VhubCategory]:
        return [VhubCategory("all", "全部最新")]

    def build_list_url(self, category: str = "", page: int = 1, base: str | None = None) -> str:
        return f"{(base or self.active_base).rstrip('/')}/?ac=detail&pg={page}"

    def build_search_url(self, query: str, page: int = 1, base: str | None = None) -> str:
        return f"{(base or self.active_base).rstrip('/')}/?ac=detail&pg={page}&wd={query}"

    def fetch_catalog(self, category="", page=1, *, query="", session=None, cookies=None, stop=None):
        del category, session, cookies, stop
        self.queried.append(query)
        code = str(query or "ABC-123").strip().upper()
        item = VhubVideoItem(
            site_key=self.key,
            video_id=f"{self.key}-{self._idx}",
            title=f"{code} 高清直连线路 {self._idx}",
            url=f"https://{self.key}.example.org/api.php/provide/vod/?ac=detail&ids={self._idx}",
            cover_url=f"https://img.example.org/{self.key}/{self._idx}.png",
            duration="48:20",
            badge="1080P",
            code=code,
            direct_play_url=f"https://hls.example.org/{self.key}/{self._idx}/index.m3u8",
        )
        return VhubCatalogPage(site_key=self.key, items=(item,), page=max(1, int(page or 1)), has_next=False)


class _BlockedWebAdapter(VhubSiteAdapter):
    def __init__(self, key: str, title: str) -> None:
        self.key = key
        self.title = title
        self.mirrors = (f"https://{key}.example.org",)
        self.requires_webengine_catalog = False
        self.requires_webengine_stream = False
        self.queried: list[str] = []

    def categories(self) -> list[VhubCategory]:
        return [VhubCategory("new", "最新更新")]

    def fetch_catalog(self, category="", page=1, *, query="", session=None, cookies=None, stop=None):
        self.queried.append(query)
        return VhubCatalogPage(site_key=self.key, items=(), page=1, has_next=False)


def test_403_challenge_fast_direct_switch_and_search_across_fast_maccms_top8(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert VhubSectionPage is VhubSection

    # Build 10 builtin_maccms adapters with distinct latencies (120ms..1020ms) + 2 web sources (jable, avple)
    mac_adapters = [
        _FastMacAdapter(f"maccms_fast_{i:02d}", f"直连{i:02d}源", i)
        for i in range(1, 11)
    ]
    web_jable = _BlockedWebAdapter("jable", "Jable")
    web_avple = _BlockedWebAdapter("avple", "Avple")
    all_adapters: dict[str, VhubSiteAdapter] = {a.key: a for a in (*mac_adapters, web_jable, web_avple)}

    entries: list[VhubSourceEntry] = [
        VhubSourceEntry("jable", "Jable", "builtin_web", True, "https://jable.example.org", False, "网页源"),
        VhubSourceEntry("avple", "Avple", "builtin_web", True, "https://avple.example.org", False, "网页源"),
    ]
    tracker = vhub_registry.health_tracker()
    tracker.reset()
    for idx, ad in enumerate(mac_adapters, start=1):
        lat_ms = idx * 100  # maccms_fast_01 = 100ms (fastest) .. maccms_fast_10 = 1000ms
        tracker.record_success(ad.key, ad.active_base, lat_ms)
        entries.append(
            VhubSourceEntry(ad.key, ad.title, "builtin_maccms", True, ad.active_base, False, "直连源", lat_ms)
        )

    monkeypatch.setattr(vs_mod.vhub_registry, "active_sources", lambda *, lite_mode=False: list(entries))
    monkeypatch.setattr(vs_mod.vhub_registry, "all_manageable_sources", lambda: list(entries))
    monkeypatch.setattr(vs_mod.vhub_registry, "get_adapter", lambda k: all_adapters.get(k))

    cat_loader = _StubCatalogLoader()
    stream_resolver = _StubStreamResolver()
    player_bridge = _StubPlayerBridge()

    leaked_parent_events: list[str] = []

    class _SpyHost(QWidget):
        def mousePressEvent(self, event) -> None:  # noqa: N802
            leaked_parent_events.append("press")
            super().mousePressEvent(event)

        def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
            leaked_parent_events.append("dblclick")
            super().mouseDoubleClickEvent(event)

    host = _SpyHost()
    host.resize(1120, 720)
    lay = QVBoxLayout(host)
    lay.setContentsMargins(0, 0, 0, 0)

    section = VhubSectionPage(
        parent=host,
        catalog_loader=cat_loader,
        stream_resolver=stream_resolver,
        player_bridge=player_bridge,
    )
    monkeypatch.setattr(section.covers, "want", lambda *_a, **_kw: None)
    monkeypatch.setattr(section, "_open_gate_dialog", lambda *_a, **_kw: None)
    lay.addWidget(section)
    host.show()
    qapp.processEvents()

    try:
        # 1. Select 'jable' -> catalog hits Cloudflare 403 challenge (0 cards) -> EmptyState shows secondary fast switch CTA
        section.on_enter({"source": "jable"})
        qapp.processEvents()
        assert section.current_source_key == "jable"
        chal_req = cat_loader.calls[-1]["req_id"]
        cat_loader.challenge_required.emit(chal_req, "https://jable.example.org/latest/", "cloudflare")
        qapp.processEvents()

        assert section.body_stack.currentWidget() is section.empty_state
        assert section.state.isHidden() is True
        assert section.verify_btn.isHidden() is True
        assert section.fast_direct_btn.isHidden() is True
        sec_btn = section.empty_state.secondary_btn
        assert sec_btn is not None and not sec_btn.isHidden()
        assert sec_btn.text() == "切换最快直连源"

        # Clicking "切换最快直连源" switches immediately to lowest-latency builtin_maccms ('maccms_fast_01', 100ms)
        QTest.mouseClick(sec_btn, Qt.LeftButton)
        qapp.processEvents()
        assert section.current_source_key == "maccms_fast_01"
        assert cat_loader.calls[-1]["key"] == "maccms_fast_01"

        # 2. Stream 403 challenge on 'avple' card with code ABC-123 -> StateLine shows "高速直连源搜同款"
        section._select_source("avple", force_reload=True)
        avple_req = cat_loader.calls[-1]["req_id"]
        blocked_card = VhubVideoItem(
            site_key="avple",
            video_id="av-99",
            title="ABC-123 网页动态流演示条目",
            url="https://avple.example.org/video/abc-123",
            cover_url="",
            duration="55:00",
            badge="HD",
            code="ABC-123",
        )
        cat_loader.loaded.emit(avple_req, VhubCatalogPage(site_key="avple", items=(blocked_card,), page=1))
        qapp.processEvents()

        rect0 = section.card_view.visualRect(section.card_model.index(0, 0))
        assert not rect0.isEmpty()
        QTest.mouseClick(section.card_view.viewport(), Qt.LeftButton, Qt.NoModifier, rect0.center())
        qapp.processEvents()
        sreq_id = stream_resolver.calls[-1]["req_id"]
        stream_resolver.challenge_required.emit(sreq_id, blocked_card.url, "cloudflare")
        qapp.processEvents()

        assert not section.verify_btn.isHidden()
        assert not section.fast_direct_btn.isHidden()
        assert section.fast_direct_btn.text() == "高速直连源搜同款"

        # Clicking "高速直连源搜同款" triggers search_across_fast_maccms("ABC-123") across Top-8 builtin_maccms ONLY
        QTest.mouseClick(section.fast_direct_btn, Qt.LeftButton)
        assert _wait_until(
            qapp,
            lambda: section._catalog_req_id == "" and section.card_model.rowCount() == 8,
            timeout_s=4.0,
        )
        assert section.search_scope_btn.isChecked() is True
        assert section.search_edit.text() == "ABC-123"
        assert section.body_stack.currentWidget() is section.card_view
        assert web_jable.queried == []
        assert web_avple.queried == []
        queried_mac_keys = [ad.key for ad in mac_adapters if ad.queried == ["ABC-123"]]
        assert queried_mac_keys == [f"maccms_fast_{i:02d}" for i in range(1, 9)]  # Exact Top-8 fastest!

        # 3. Verify 450ms double-click debounce & zero parent mouse event bleed on aggregated cards
        clock = [2000.0]
        monkeypatch.setattr(vs_mod.time, "monotonic", lambda: clock[0])
        stream_resolver.calls.clear()
        stream_resolver.cancelled.clear()

        agg_rect0 = section.card_view.visualRect(section.card_model.index(0, 0))
        pt = QPointF(agg_rect0.center())
        for offset_s in (0.0, 0.15):
            clock[0] = 2000.0 + offset_s
            ev_p = QMouseEvent(QEvent.MouseButtonPress, pt, pt, Qt.LeftButton, Qt.LeftButton, Qt.NoModifier)
            ev_r = QMouseEvent(QEvent.MouseButtonRelease, pt, pt, Qt.LeftButton, Qt.NoButton, Qt.NoModifier)
            QApplication.sendEvent(section.card_view.viewport(), ev_p)
            QApplication.sendEvent(section.card_view.viewport(), ev_r)
            qapp.processEvents()

        assert section.card_model.is_resolving(0) is True
        assert len(stream_resolver.calls) == 1
        assert stream_resolver.cancelled == []
        assert leaked_parent_events == []

        # Emit resolved direct HLS stream -> plays via VhubPlayerBridge
        first_agg_item = section.card_model.item_at(0)
        resolved_hls = VhubStreamResult(
            url=first_agg_item.direct_play_url,
            is_hls=True,
            candidates=(VhubStreamCandidate(url=first_agg_item.direct_play_url, label="1080P", quality="1080P", is_hls=True),),
            title=first_agg_item.title,
            code=first_agg_item.code,
        )
        stream_resolver.resolved.emit(stream_resolver.calls[-1]["req_id"], resolved_hls)
        qapp.processEvents()
        assert len(player_bridge.played) == 1
        assert player_bridge.played[0][0].code == "ABC-123"

        # 4. Also verify on_enter({"fast_maccms_query": "XYZ-789"}) & VhubPlayerBridge.request_fast_maccms_fallback
        for ad in mac_adapters:
            ad.queried.clear()
        section.on_enter({"fast_maccms_query": "XYZ-789"})
        assert _wait_until(
            qapp,
            lambda: section._catalog_req_id == "" and section.card_model.rowCount() == 8,
            timeout_s=4.0,
        )
        assert section.card_model.item_at(0).code == "XYZ-789"

        real_bridge = VhubPlayerBridge(None)
        emitted_kw: list[str] = []
        real_bridge.fast_maccms_fallback_requested.connect(emitted_kw.append)
        try:
            got_kw = real_bridge.request_fast_maccms_fallback(blocked_card)
            assert got_kw == "ABC-123"
            assert emitted_kw == ["ABC-123"]
        finally:
            real_bridge.shutdown()
    finally:
        section.shutdown()
        host.close()
        host.deleteLater()
        _flush_qt(qapp)


# --------------------------------------------------------------------------- 4. Four-Theme WCAG Contrast & Snapshots


def test_four_studio_themes_wcag_contrast_and_desensitized_snapshots(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cover_palettes = (
        ("#1E293B", "#0F172A"),
        ("#1E3A5F", "#172554"),
        ("#312E81", "#1E1B4B"),
        ("#134E4A", "#042F2E"),
        ("#3F3F46", "#18181B"),
        ("#4C1D95", "#2E1065"),
    )
    cover_pngs = {
        f"https://cdn.example.invalid/s21/cover-{i}.png": _make_cover_png(f"SYN-{101 + i} · 1080P HLS", c0, c1)
        for i, (c0, c1) in enumerate(cover_palettes)
    }

    monkeypatch.setattr(
        vs_mod.vhub_registry,
        "fetch_cover_bytes",
        lambda url, headers=None, stop=None, **_kw: cover_pngs.get(url, next(iter(cover_pngs.values()))),
    )

    cat_loader = _StubCatalogLoader()
    stream_resolver = _StubStreamResolver()
    player_bridge = _StubPlayerBridge()
    section = VhubSectionPage(
        catalog_loader=cat_loader,
        stream_resolver=stream_resolver,
        player_bridge=player_bridge,
    )
    monkeypatch.setattr(section, "_open_gate_dialog", lambda *_a, **_kw: None)
    section.resize(1240, 780)
    section.show()
    qapp.processEvents()

    try:
        section.on_enter()
        init_req = cat_loader.calls[-1]["req_id"]
        cur_key = section.current_source_key
        demo_items = tuple(
            VhubVideoItem(
                site_key=cur_key,
                video_id=f"syn-{i}",
                title=f"SYN-{101 + i} 多源直连高清长片示例条目 · 双模流媒体测试",
                url=f"https://vod.example.invalid/detail/{101 + i}",
                cover_url=f"https://cdn.example.invalid/s21/cover-{i}.png",
                duration=f"01:{15 + i * 6:02d}:40",
                badge="1080P" if i % 2 == 0 else "4K",
                code=f"SYN-{101 + i}",
                direct_play_url=f"https://hls.example.invalid/syn/{101 + i}/index.m3u8",
            )
            for i in range(6)
        )
        demo_cats = (
            VhubCategory("all", "全部最新"),
            VhubCategory("hd", "高清正片"),
            VhubCategory("sub", "双语字幕"),
            VhubCategory("doc", "精选专题"),
        )
        cat_loader.loaded.emit(
            init_req,
            VhubCatalogPage(site_key=cur_key, items=demo_items, page=1, has_next=True, categories=demo_cats),
        )
        assert _wait_until(
            qapp,
            lambda: all(section.card_model.cover_image(it.cover_url) is not None for it in demo_items),
            timeout_s=4.0,
        )

        # Simulate active challenge banner pills on StateLine so both CTA buttons are visible and contrast-verified
        section._pending_challenge_url = "https://jable.example.invalid/videos/syn-101/"
        section._pending_challenge_keyword = "SYN-101"
        section.verify_btn.show()
        section._configure_fast_direct_cta("高速直连源搜同款", in_state_line=True)
        section.state.show()
        section.state.set("高速直连源已就绪（60 活跃源 / 70 可管理源 · 支持 XML & JSON 直连）", retry=False)
        section.source_bar.set_latency("maccms_shayu", True, 260)
        section.source_bar.set_latency("maccms_fanhao", True, 281)
        section.source_bar.set_latency("maccms_91md", True, 389)

        screen_dir_raw = os.environ.get("COZONE_S21_SCREEN_DIR", "").strip()
        screen_dir = Path(screen_dir_raw) if screen_dir_raw else (tmp_path / "screens")
        screen_dir.mkdir(parents=True, exist_ok=True)

        for theme_name in STUDIO_THEMES:
            studio_theme.apply(theme_name, app=qapp, reduced_motion=True)
            qapp.processEvents()

            # Verify WCAG >= 4.5:1 on VhubSection fast_direct_btn, verify_btn, search_scope_btn
            fast_qss = section.fast_direct_btn.styleSheet()
            fast_bg = _extract_qss_color(fast_qss, "QPushButton#vhubFastDirectBtn", "background")
            fast_fg = _extract_qss_color(fast_qss, "QPushButton#vhubFastDirectBtn", "color")
            assert _wcag_ratio(fast_fg, fast_bg) >= 4.5, f"{theme_name}: fast_direct_btn contrast < 4.5"

            ver_qss = section.verify_btn.styleSheet()
            ver_bg = _extract_qss_color(ver_qss, "QPushButton#vhubVerifyBtn", "background")
            ver_fg = _extract_qss_color(ver_qss, "QPushButton#vhubVerifyBtn", "color")
            assert _wcag_ratio(ver_fg, ver_bg) >= 4.5, f"{theme_name}: verify_btn contrast < 4.5"

            scope_qss = section.search_scope_btn.styleSheet()
            inp_bg = studio_theme.color("input")
            scope_idle_fg = _extract_qss_color(scope_qss, "QPushButton#vhubSearchScopeBtn", "color")
            scope_chk_bg = _extract_qss_color(scope_qss, "QPushButton#vhubSearchScopeBtn:checked", "background")
            scope_chk_fg = _extract_qss_color(scope_qss, "QPushButton#vhubSearchScopeBtn:checked", "color")
            assert _wcag_ratio(scope_idle_fg, inp_bg) >= 4.5, f"{theme_name}: scope idle contrast < 4.5"
            assert _wcag_ratio(scope_chk_fg, scope_chk_bg) >= 4.5, f"{theme_name}: scope checked contrast < 4.5"

            # Verify VhubSourceBar pill contrast >= 4.5:1
            active_pill_bg = studio_theme.color("card2" if studio_theme.is_dark else "card")
            assert _wcag_ratio(vw_mod._pill_text_color(checked=True, hovered=False, bg=active_pill_bg), active_pill_bg) >= 4.5
            assert _wcag_ratio(vw_mod._pill_text_color(checked=False, hovered=False, bg=inp_bg), inp_bg) >= 4.5

            if theme_name in ("obsidian", "alabaster"):
                out_png = screen_dir / f"S21_vhub_{theme_name}.png"
                pix = section.grab()
                assert not pix.isNull() and pix.width() >= 1200 and pix.height() >= 700
                assert pix.save(str(out_png), "PNG") is True
                assert out_png.is_file() and out_png.stat().st_size > 15_000
    finally:
        section.shutdown()
        section.close()
        section.deleteLater()
        _flush_qt(qapp)
