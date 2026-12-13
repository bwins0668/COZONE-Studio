"""COZONE v0.98.0 Wave-2 offline gate suite: 28 compliant vhub sources, proxy pool, fast Tier-2 skip, SWR & infinite scroll.

Strictly 100% offline: zero public network requests, all env/app_dir isolated under ``tmp_path``,
local sanitized fixtures & synthetic payloads only, and deterministic widget/timer teardown.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QObject, Signal
from PySide6.QtWidgets import QApplication

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "vhub"

EXPECTED_28_KEYS: tuple[str, ...] = (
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
EXPECTED_WEBENGINE_KEYS: frozenset[str] = frozenset({"jable", "avple"})


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _flush_qt(qapp: QApplication, rounds: int = 3) -> None:
    for _ in range(rounds):
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        qapp.processEvents()


def _wait_until(qapp: QApplication, predicate, timeout_s: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        qapp.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    qapp.processEvents()
    return bool(predicate())


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Isolate env paths & app_dir() under tmp_path and reset registry/focus state."""
    from cozone.core import db_credentials, settings, vhub_models, vhub_registry
    from cozone.gui.studio.media_focus import reset_media_focus_for_tests

    app_root = tmp_path / "app"
    appdata = tmp_path / "appdata"
    localappdata = tmp_path / "localappdata"
    home = tmp_path / "home"
    temp = tmp_path / "temp"
    for folder in (app_root, appdata, localappdata, home, temp):
        folder.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("APPDATA", str(appdata))
    monkeypatch.setenv("LOCALAPPDATA", str(localappdata))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("TEMP", str(temp))
    monkeypatch.setenv("TMP", str(temp))
    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    monkeypatch.setenv("OG_SKIP_ONBOARDING", "1")
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")

    monkeypatch.setattr(settings, "app_dir", lambda: app_root)
    monkeypatch.setattr(vhub_registry, "app_dir", lambda: app_root)
    monkeypatch.setattr(db_credentials, "default_credentials_path", lambda: app_root / "db-module" / "c.bin")
    for mod_name in (
        "cozone.gui.studio.vhub_browser",
        "cozone.gui.studio.vhub_section",
        "cozone.gui.studio.cinema_player",
    ):
        mod = sys.modules.get(mod_name)
        if mod is not None and hasattr(mod, "app_dir"):
            monkeypatch.setattr(mod, "app_dir", lambda: app_root)

    # Reset cached settings lookup in vhub_models so each test sees fresh isolated settings.
    with vhub_models._SETTINGS_CACHE_LOCK:
        vhub_models._SETTINGS_CACHE_KEY = None
        vhub_models._SETTINGS_CACHE_OBJ = None

    vhub_registry.reload_registry()
    vhub_registry.health_tracker().reset()
    reset_media_focus_for_tests()
    try:
        yield app_root
    finally:
        reset_media_focus_for_tests()
        vhub_registry.health_tracker().reset()
        vhub_registry.reload_registry()


# ------------------------------------------------------------------ 1. 28 built-in sources & compliance filter


def test_28_builtin_sources_lite_mode_and_compliance_filters():
    from cozone.core import vhub_registry
    from cozone.core.vhub_models import VhubVideoItem, is_compliant_vhub_text
    from cozone.core.vhub_sites.javbangers import create_adapter as make_javbangers
    from cozone.core.vhub_sites.maccms import MacCmsVodAdapter
    from cozone.core.vhub_sites.redtube import create_adapter as make_redtube
    from cozone.core.vhub_sites.tnaflix import create_adapter as make_tnaflix

    # A. Preserves all 34 v1.0 core sources in exact prefix order within the 60 active sources (58 in lite_mode=True).
    full_entries = vhub_registry.active_sources(lite_mode=False)
    full_keys = tuple(e.key for e in full_entries)
    assert full_keys[: len(EXPECTED_28_KEYS)] == EXPECTED_28_KEYS
    assert set(EXPECTED_28_KEYS).issubset(full_keys)
    assert len(full_entries) == 60

    lite_entries = vhub_registry.active_sources(lite_mode=True)
    expected_lite_prefix = tuple(k for k in EXPECTED_28_KEYS if k not in EXPECTED_WEBENGINE_KEYS)
    lite_keys = tuple(e.key for e in lite_entries)
    assert lite_keys[: len(expected_lite_prefix)] == expected_lite_prefix
    assert set(lite_keys) == set(full_keys) - EXPECTED_WEBENGINE_KEYS
    assert len(lite_entries) == 58
    # Verify zero QtWebEngine import in a clean Lite-mode Python process (immune to earlier GUI test imports).
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys; from cozone.core import vhub_registry as r; "
                "ents = r.active_sources(lite_mode=True); "
                "assert len(ents) == 58; "
                "[r.get_adapter(e.key) for e in ents]; "
                "assert 'PySide6.QtWebEngineCore' not in sys.modules; "
                "assert 'PySide6.QtWebEngineWidgets' not in sys.modules"
            ),
        ],
        capture_output=True,
        text=True,
        cwd=str(Path(__file__).resolve().parent.parent),
        timeout=20,
        check=False,
    )
    assert probe.returncode == 0, f"Lite-mode zero-WebEngine check failed: {probe.stderr}"

    # B. Mandatory compliance filter: drops forbidden tokens & non-video categories.
    for bad_title in ("针孔偷拍合集", "厕拍隐藏视角", "未成年违规测试", "暗网流出版"):
        assert is_compliant_vhub_text(bad_title) is False
    for bad_cat in ("热门小说", "精选美图", "高清图片", "娱乐资讯", "偷拍专区"):
        assert is_compliant_vhub_text(bad_cat, is_category=True) is False
    assert is_compliant_vhub_text("高清中文影视", is_category=True) is True
    assert is_compliant_vhub_text("SYN-098 高清正片") is True

    # C. MacCmsVodAdapter hard-drops forbidden categories & items in catalog JSON.
    mac = MacCmsVodAdapter(
        key="maccms_test",
        title="测试采集源",
        api_url="https://api.example.invalid/api.php/provide/vod/",
    )
    payload = {
        "page": 1,
        "pagecount": 2,
        "class": [
            {"type_id": 1, "type_name": "高清精选"},
            {"type_id": 2, "type_name": "偷拍专区"},
            {"type_id": 3, "type_name": "成人小说"},
            {"type_id": 4, "type_name": "精选美图"},
            {"type_id": 5, "type_name": "热播资讯"},
        ],
        "list": [
            {
                "vod_id": 101,
                "vod_name": "SYN-101 正常合规影片",
                "type_name": "高清精选",
                "vod_pic": "https://img.example.invalid/101.jpg",
                "vod_play_url": "正片$https://cdn.example.invalid/101/index.m3u8",
                "vod_remarks": "1080P",
            },
            {
                "vod_id": 102,
                "vod_name": "针孔偷拍违规片段",
                "type_name": "高清精选",
                "vod_pic": "https://img.example.invalid/102.jpg",
                "vod_play_url": "正片$https://cdn.example.invalid/102/index.m3u8",
            },
            {
                "vod_id": 103,
                "vod_name": "SYN-103 正常标题但分类违规",
                "type_name": "精选美图",
                "vod_pic": "https://img.example.invalid/103.jpg",
                "vod_play_url": "正片$https://cdn.example.invalid/103/index.m3u8",
            },
            {
                "vod_id": 104,
                "vod_name": "未成年违禁词标题",
                "type_name": "高清精选",
                "vod_pic": "https://img.example.invalid/104.jpg",
                "vod_play_url": "正片$https://cdn.example.invalid/104/index.m3u8",
            },
        ],
    }
    parsed = mac.parse_catalog_json(
        json.dumps(payload),
        base_url="https://api.example.invalid/api.php/provide/vod/",
        page=1,
    )
    cat_labels = [c.label for c in parsed.categories]
    assert "高清精选" in cat_labels
    for forbidden_label in ("偷拍专区", "成人小说", "精选美图", "热播资讯"):
        assert forbidden_label not in cat_labels
    assert [it.video_id for it in parsed.items] == ["101"]

    # D. JavBangersAdapter drops is_private cards while keeping public cards.
    jb = make_javbangers()
    jb_html = """
    <html><body>
      <div class="video-list">
        <div class="video-item">
          <a href="/video/7001/public-clip" title="SYN-701 Public Playable" class="thumb">
            <img class="cover" data-original="https://jav.cdntrex.com/contents/7001/1.jpg" />
          </a>
          <div class="hd-text-icon">1080p</div>
          <div class="durations">25:10</div>
        </div>
        <div class="video-item private">
          <a href="https://www.javbangers.com/video/7002/locked-private" title="Locked Private Clip" class="thumb">
            <img class="cover" data-src="https://jav.cdntrex.com/contents/7002/1.jpg" />
          </a>
          <span class="ico-private">Private</span>
          <div class="durations">18:40</div>
        </div>
      </div>
    </body></html>
    """
    jb_page = jb.parse_catalog_html(jb_html, base_url="https://www.javbangers.com/latest-updates/1/", page=1)
    assert [it.video_id for it in jb_page.items] == ["7001"]

    # E. TnaFlixAdapter & RedTubeAdapter resolve streams cleanly against offline fixtures.
    tna = make_tnaflix()
    tna_detail_html = (FIXTURES_DIR / "tnaflix_detail.html").read_text(encoding="utf-8")
    tna_item = VhubVideoItem(
        site_key="tnaflix",
        video_id="9723257",
        title="Fixture TnaFlix Item",
        url="https://www.tnaflix.com/hd-videos/sample-item/video9723257",
        cover_url="https://img.tnaflix.com/thumbs/9723257.jpg",
    )
    tna_stream = tna.parse_stream_html(tna_detail_html, tna_item)
    assert tna_stream is not None
    assert tna_stream.url.startswith("https://")
    assert len(tna_stream.candidates) >= 3
    assert tna_stream.candidates[0].quality == "1080P"

    rt = make_redtube()
    rt_detail_html = (FIXTURES_DIR / "redtube_detail.html").read_text(encoding="utf-8")
    rt_hls_json = (FIXTURES_DIR / "redtube_hls.json").read_text(encoding="utf-8")
    rt_item = VhubVideoItem(
        site_key="redtube",
        video_id="190266711",
        title="Fixture RedTube Item",
        url="https://www.redtube.com/190266711",
        cover_url="https://ei-ph.rdtcdn.com/videos/202404/25/451553981/thumbs_5/14.jpg",
    )

    class _FakeResp:
        def __init__(self, body: str, url: str) -> None:
            self.status_code = 200
            self.url = url
            self.encoding = "utf-8"
            self._raw = body.encode("utf-8")

        def raise_for_status(self) -> None:
            pass

        def iter_content(self, chunk_size: int = 8192):
            yield self._raw

        def close(self) -> None:
            pass

    class _FixtureSession:
        def get(self, url: str, **_kw):
            if "/media/hls" in url:
                return _FakeResp(rt_hls_json, url)
            return _FakeResp(rt_detail_html, url)

    rt_stream = rt.resolve_stream_static(rt_item, session=_FixtureSession())
    assert rt_stream is not None
    assert rt_stream.is_hls is True
    assert rt_stream.url.startswith("https://")
    assert [c.quality for c in rt_stream.candidates] == ["720P", "480P", "240P"]


# ------------------------------------------------------------------ 2. Proxy forwarding & pooled keep-alive sessions


def test_proxy_forwarding_and_pooled_keepalive_sessions(monkeypatch: pytest.MonkeyPatch):
    from cozone.core import vhub_models, vhub_registry
    from cozone.core.vhub_sites.tnaflix import create_adapter as make_tnaflix

    proxy_url = "http://127.0.0.1:7890"
    monkeypatch.setattr(vhub_models, "get_vhub_proxy_url", lambda: proxy_url)

    pooled_sess = vhub_models.get_vhub_http_session()
    assert pooled_sess.trust_env is False
    assert pooled_sess.get_adapter("https://example.invalid")._pool_maxsize == 24

    png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
    recorded_calls: list[tuple[int, str, dict[str, Any]]] = []

    class _FakeResp:
        def __init__(self, url: str, data: bytes) -> None:
            self.status_code = 200
            self.url = url
            self.encoding = "utf-8"
            self._data = data

        def raise_for_status(self) -> None:
            pass

        def iter_content(self, chunk_size: int = 8192):
            yield self._data

        def close(self) -> None:
            pass

    def _spy_get(url: str, **kwargs):
        recorded_calls.append((id(pooled_sess), str(url), dict(kwargs)))
        if "cover.png" in str(url):
            return _FakeResp(str(url), png_bytes)
        return _FakeResp(str(url), b"<html><body>ok</body></html>")

    monkeypatch.setattr(pooled_sess, "get", _spy_get)

    # 1) VhubSiteAdapter._http_get_text
    adapter = make_tnaflix()
    html, _final = adapter._http_get_text("https://www.tnaflix.com/new")
    assert "ok" in html

    # 2) vhub_registry.fetch_cover_bytes
    got_bytes = vhub_registry.fetch_cover_bytes("https://img.tnaflix.com/cover.png")
    assert got_bytes == png_bytes

    # 3) vhub_registry.probe_source_latency
    ok, latency_ms, _msg = vhub_registry.probe_source_latency("tnaflix")
    assert ok is True
    assert latency_ms >= 1

    assert len(recorded_calls) == 3
    session_ids = {sid for sid, _url, _kw in recorded_calls}
    assert session_ids == {id(pooled_sess)}, "All 3 callers must reuse the same thread-local pooled Session"
    for _sid, url, kw in recorded_calls:
        assert kw.get("proxies") == {"http": proxy_url, "https": proxy_url}, (
            f"Missing forwarded proxies for {url}: {kw.get('proxies')}"
        )


# ------------------------------------------------------------------ 3. Fast Tier-2 skip on requires_webengine_stream


def test_stream_resolver_skips_tier1_for_webengine_adapter_with_empty_cookies(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
):
    from cozone.core.vhub_models import VhubSiteAdapter, VhubStreamResult, VhubVideoItem
    from cozone.core.vhub_resolver import VhubStreamResolver

    tier1_calls: list[str] = []

    class _WebEngineOnlyAdapter(VhubSiteAdapter):
        key = "webengine_only_test"
        title = "WebEngine Test"
        mirrors = ("https://dynamic.example.invalid",)
        requires_webengine_catalog = True
        requires_webengine_stream = True

        def resolve_stream_static(self, item, *, session=None, cookies=None, stop=None):
            tier1_calls.append(item.url)
            return VhubStreamResult(url="https://cdn.example.invalid/static.m3u8", is_hls=True)

    adapter = _WebEngineOnlyAdapter()
    item = VhubVideoItem(
        site_key="webengine_only_test",
        video_id="we-1",
        title="SYN-WE1 Dynamic Item",
        url="https://dynamic.example.invalid/watch/we-1",
        cover_url="",
    )

    resolver = VhubStreamResolver()
    tier2_starts: list[str] = []
    monkeypatch.setattr(resolver, "_start_tier2", lambda req_id, *_a, **_kw: tier2_starts.append(str(req_id)))
    try:
        # Empty cookies -> skips Tier-1 static HTTP completely (0 Tier-1 calls) and jumps straight to Tier-2!
        req_id = resolver.resolve_async(item, adapter=adapter, profile=None, cookies=None)
        assert _wait_until(qapp, lambda: req_id in tier2_starts, timeout_s=3.0)
        assert tier1_calls == [], f"Expected 0 Tier-1 static HTTP calls with empty cookies, got {tier1_calls}"

        # With clearance cookies present, Tier-1 IS attempted and resolves immediately without Tier-2.
        resolved_out: list[tuple[str, Any]] = []
        resolver.resolved.connect(lambda rid, res: resolved_out.append((rid, res)))
        req_id_2 = resolver.resolve_async(
            item,
            adapter=adapter,
            profile=None,
            cookies={"cf_clearance": "valid-token"},
        )
        assert _wait_until(qapp, lambda: any(r == req_id_2 for r, _ in resolved_out), timeout_s=3.0)
        assert tier1_calls == [item.url]
    finally:
        resolver.shutdown()
        _flush_qt(qapp)


# ------------------------------------------------------------------ 4. SWR _catalog_cache & Automatic Infinite Scroll


def test_vhub_section_swr_catalog_cache_and_infinite_scroll(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
):
    from cozone.core import vhub_registry
    from cozone.core.vhub_models import VhubCatalogPage, VhubSiteAdapter, VhubVideoItem
    from cozone.gui.studio.vhub_section import VhubSection

    def _make_items(page_num: int, count: int) -> tuple[VhubVideoItem, ...]:
        base_idx = (page_num - 1) * 100
        return tuple(
            VhubVideoItem(
                site_key="maccms_shayu",
                video_id=f"p{page_num}-v{i}",
                title=f"SYN-{base_idx + i:03d} 缓存与滚动测试 {i}",
                url=f"https://site.example.invalid/watch/{base_idx + i}",
                cover_url="",
                duration="20:00",
                badge="HD",
            )
            for i in range(1, count + 1)
        )

    page1_items = _make_items(1, 24)
    page2_items = _make_items(2, 12)
    bg_fetch_calls: list[int] = []

    class _FakeStaticAdapter(VhubSiteAdapter):
        key = "maccms_shayu"
        title = "测试直连源"
        mirrors = ("https://site.example.invalid",)
        requires_webengine_catalog = False
        requires_webengine_stream = False

        def fetch_catalog(self, category="", page=1, *, query="", session=None, cookies=None, stop=None):
            bg_fetch_calls.append(int(page))
            if int(page) == 2:
                return VhubCatalogPage(
                    site_key="maccms_shayu",
                    items=page2_items,
                    page=2,
                    has_next=False,
                )
            return VhubCatalogPage(
                site_key="maccms_shayu",
                items=page1_items,
                page=1,
                has_next=True,
            )

    fake_adapter = _FakeStaticAdapter()
    monkeypatch.setattr(vhub_registry, "get_adapter", lambda key: fake_adapter if key == "maccms_shayu" else None)

    class _SpyCatalogLoader(QObject):
        loaded = Signal(str, object)
        challenge_required = Signal(str, str, str)
        failed = Signal(str, str)

        def __init__(self) -> None:
            super().__init__()
            self._seq = 0
            self.calls: list[dict[str, Any]] = []

        def load_async(self, adapter, *, category="", page=1, query="", profile=None, cookies=None) -> str:
            self._seq += 1
            req_id = f"cat-{self._seq}"
            self.calls.append({"req_id": req_id, "site_key": adapter.key, "page": int(page), "query": query})
            return req_id

        def cancel(self, *_a, **_kw) -> None:
            pass

        def shutdown(self) -> None:
            pass

    class _NoopResolver(QObject):
        resolved = Signal(str, object)
        challenge_required = Signal(str, str, str)
        failed = Signal(str, str)

        def resolve_async(self, *_a, **_kw) -> str:
            return "r-1"

        def cancel(self, *_a, **_kw) -> None:
            pass

        def shutdown(self) -> None:
            pass

    cat_loader = _SpyCatalogLoader()
    section = VhubSection(
        host=None,
        catalog_loader=cat_loader,
        stream_resolver=_NoopResolver(),
    )
    section.resize(900, 480)
    section.show()
    qapp.processEvents()
    try:
        # Select our adapter & load Page 1 -> initially cache miss (skeleton), then populate cache.
        section._select_source("maccms_shayu", force_reload=True)
        qapp.processEvents()
        req1 = cat_loader.calls[-1]["req_id"]
        assert section.body_stack.currentWidget() is section.skeleton
        cat_loader.loaded.emit(
            req1,
            VhubCatalogPage(site_key="maccms_shayu", items=page1_items, page=1, has_next=True),
        )
        qapp.processEvents()
        assert section.body_stack.currentWidget() is section.card_view
        assert section.card_model.rowCount() == 24

        # Visit Page 2 -> cache miss shows skeleton, then loads Page 2.
        section._on_page(2)
        qapp.processEvents()
        req2 = cat_loader.calls[-1]["req_id"]
        assert cat_loader.calls[-1]["page"] == 2
        assert section.body_stack.currentWidget() is section.skeleton
        cat_loader.loaded.emit(
            req2,
            VhubCatalogPage(site_key="maccms_shayu", items=page2_items, page=2, has_next=False),
        )
        qapp.processEvents()
        assert section.card_model.rowCount() == 12

        # Visit Page 1 again -> 0ms SWR hit from _catalog_cache (ZERO skeleton flash!) + silent load_async!
        stack_widgets_seen: list[object] = []
        orig_set_cur = section.body_stack.setCurrentWidget

        def _spy_set_cur(w):
            stack_widgets_seen.append(w)
            return orig_set_cur(w)

        monkeypatch.setattr(section.body_stack, "setCurrentWidget", _spy_set_cur)
        calls_before = len(cat_loader.calls)
        section._on_page(1)
        # Check IMMEDIATELY before any load_async completion arrives!
        assert section.body_stack.currentWidget() is section.card_view
        assert section.skeleton not in stack_widgets_seen, "SWR cache hit MUST NOT flash skeleton"
        assert section.card_model.rowCount() == 24
        assert len(cat_loader.calls) == calls_before + 1
        assert cat_loader.calls[-1]["page"] == 1

        # Complete the SWR revalidation so _catalog_req_id clears and infinite scroll can trigger cleanly.
        req1_swr = cat_loader.calls[-1]["req_id"]
        cat_loader.loaded.emit(
            req1_swr,
            VhubCatalogPage(site_key="maccms_shayu", items=page1_items, page=1, has_next=True),
        )
        qapp.processEvents()
        assert section._catalog_req_id == ""
        assert section._has_next is True

        # Remove Page 2 from _catalog_cache so infinite scroll truly triggers background Page-2 load!
        p2_key = section._catalog_cache_key("maccms_shayu", section._category, 2, section._query)
        section._catalog_cache.pop(p2_key, None)

        append_calls: list[int] = []
        orig_append = section.card_model.append_items

        def _spy_append(items):
            append_calls.append(len(list(items)))
            return orig_append(items)

        monkeypatch.setattr(section.card_model, "append_items", _spy_append)

        # Ensure scrollbar has non-zero range, then scroll to >= 80%.
        section.card_view.doItemsLayout()
        qapp.processEvents()
        sb = section.card_view.verticalScrollBar()
        assert sb.maximum() > 0, "Expected scrollable card_view with 24 cards in 480px viewport"
        target_pos = max(1, int(sb.maximum() * 0.85))
        sb.setValue(target_pos)
        scroll_before = sb.value()
        assert scroll_before >= int(sb.maximum() * 0.8)

        assert _wait_until(
            qapp,
            lambda: section.card_model.rowCount() == 36 and len(append_calls) == 1,
            timeout_s=4.0,
        ), f"Infinite scroll did not append Page 2 (rows={section.card_model.rowCount()}, bg={bg_fetch_calls})"

        assert bg_fetch_calls == [2]
        assert append_calls == [12]
        assert section._page == 2
        assert sb.value() >= int(scroll_before * 0.8) and sb.value() > 0, (
            f"Infinite scroll reset scroll position! before={scroll_before}, after={sb.value()}"
        )
    finally:
        section.shutdown()
        section.close()
        section.deleteLater()
        _flush_qt(qapp)
