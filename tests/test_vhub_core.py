"""Offline unit tests for vhub_models, vhub_resolver, and vhub_registry (zero network, Lite-safe)."""
from __future__ import annotations

import base64
from pathlib import Path
import sys
import time
from urllib.parse import quote

import pytest
from PySide6.QtWidgets import QApplication

from cozone.core import vhub_models as vm
from cozone.core import vhub_registry as vr
from cozone.core import vhub_resolver as vres
from cozone.core.vhub_sites import GenericWebSiteAdapter, MacCmsVodAdapter

FIXTURE_DETAIL = Path(__file__).resolve().parent / "fixtures" / "vhub" / "missav_detail.html"

_JPEG_BYTES = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
_PNG_BYTES = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108020000009077"
    "53de0000000c4944415408d763f8cfc000000301010018dd8db00000000049"
    "454e44ae426082"
)
_WEBP_BYTES = b"RIFF\x18\x00\x00\x00WEBPVP8 \x0c\x00\x00\x00\x00\x00\x00\x00"
_GIF_BYTES = b"GIF89a\x01\x00\x01\x00\x00\x00\x00;"


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def clean_vhub_registry(tmp_path, monkeypatch):
    monkeypatch.setattr(vr, "sources_path", lambda: tmp_path / "vhub_sources.json")
    vr.reload_registry()
    yield
    vr.reload_registry()


# ---------------------------------------------------------------------- URL guard & models
@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "javascript:alert(1)",
        "file:///C:/Windows/win.ini",
        "ftp://example.org/file.mp4",
        "data:text/html,<h1>hi</h1>",
        "https://user:pass@example.org/watch",
        "https://example.org/path\nnewline",
        "https://instagram.com/reel/abc",
        "https://www.instagram.com/p/xyz/",
        "https://scontent.cdninstagram.com/v/video.mp4",
        "https://instagr.am/p/123",
        "http://darkservice123.onion/watch",
        "https://lclf.cc/video/1",
        "https://cg51.net/archives/1",
        "https://www.cgw.tv/v/1",
        "https://hjsq.vip/post/1",
        "https://qysq.app/v/1",
        "https://51cg1.com/archives/1",
        "https://www.haijiao2025.com/post/1",
        "http://localhost:8080/api",
        "http://127.0.0.1:8080/api",
        "http://[::1]:8080/api",
        "http://10.0.0.1/api",
        "http://192.168.1.10/api",
        "http://169.254.169.254/latest/meta-data/",
        "http://internal.local/api",
    ],
)
def test_validate_vhub_url_rejects_forbidden_and_ssrf(bad_url: str) -> None:
    with pytest.raises(ValueError):
        vm.validate_vhub_url(bad_url)


def test_validate_vhub_url_accepts_public_and_insav_non_instagram() -> None:
    assert vm.validate_vhub_url("https://missav.ws/dm278/chinese-subtitle") == "https://missav.ws/dm278/chinese-subtitle"
    assert vm.validate_vhub_url("https://insav.example.org/video/42") == "https://insav.example.org/video/42"
    assert vm.validate_vhub_url("http://127.0.0.1:9999/test.m3u8", allow_loopback_for_tests=True) == (
        "http://127.0.0.1:9999/test.m3u8"
    )
    # Even with allow_loopback_for_tests=True, private LAN & compliance targets remain blocked
    with pytest.raises(ValueError):
        vm.validate_vhub_url("http://10.0.0.1/api", allow_loopback_for_tests=True)
    with pytest.raises(ValueError):
        vm.validate_vhub_url("https://instagram.com/reel/1", allow_loopback_for_tests=True)
    with pytest.raises(ValueError):
        vm.validate_vhub_url("https://51cg1.com/v/1", allow_loopback_for_tests=True)


def test_models_and_challenge_detection() -> None:
    item = vm.VhubVideoItem(
        site_key="missav",
        video_id="hmn-916",
        title="HMN-916 Sample",
        url="https://missav.ws/hmn-916",
        cover_url="https://d.surrit.com/hmn-916/cover-t.jpg",
        cover_headers=(("User-Agent", vm.DEFAULT_DESKTOP_UA), ("Referer", "https://missav.ws/")),
    )
    assert item.cover_headers_dict()["Referer"] == "https://missav.ws/"
    assert vm.extract_av_code("HMN-916 【字幕】") == "HMN-916"
    assert vm.extract_av_code("FC2-PPV-1234567 title") == "FC2-PPV-1234567"

    err = vm.VhubChallengeError("need cf", url="https://missav.ws/", kind="cloudflare")
    assert err.url == "https://missav.ws/"
    assert err.kind == "cloudflare"

    assert vm.detect_challenge_kind("<title>Just a moment...</title>", status_code=403) == "cloudflare"
    assert vm.detect_challenge_kind("<title>請稍候</title>", status_code=200) == "cloudflare"
    assert vm.detect_challenge_kind("<div>年满18岁方可进入</div>", status_code=200) == "age_gate"
    assert vm.detect_challenge_kind("<html><title>Normal</title><video src='a.mp4'></video></html>") is None


# ---------------------------------------------------------------------- Dean Edwards & static extractors
def test_unpack_dean_edwards_real_missav_fixture() -> None:
    assert FIXTURE_DETAIL.is_file()
    html = FIXTURE_DETAIL.read_text(encoding="utf-8")
    blocks = vres.unpack_dean_edwards(html)
    assert blocks
    combined = "\n".join(blocks)
    assert "https://c.surrit.com/96dd8eee-8b1e-4e36-9b71-d976e21c7eda/playlist.m3u8" in combined
    assert "https://c.surrit.com/96dd8eee-8b1e-4e36-9b71-d976e21c7eda/720p/video.m3u8" in combined


def test_unpack_dean_edwards_base62_and_nested() -> None:
    # Base-62 tokens: index 36 -> 'A', index 37 -> 'B'
    syms = [""] * 36 + ["https", "stream.example.org"]
    sym_str = "|".join(syms)
    snippet = (
        "eval(function(p,a,c,k,e,d){e=function(c){return(c<a?'':e(parseInt(c/a)))+"
        "((c=c%a)>35?String.fromCharCode(c+29):c.toString(36))};return p}"
        f"(\"var hlsUrl=\\\"A://B/live/master.m3u8\\\";\",62,38,\"{sym_str}\".split(\"|\"),0,{{}}))"
    )
    unpacked = vres.unpack_dean_edwards(snippet)
    assert len(unpacked) == 1
    assert 'var hlsUrl="https://stream.example.org/live/master.m3u8";' == unpacked[0]


def test_extract_static_streams_real_missav_fixture() -> None:
    html = FIXTURE_DETAIL.read_text(encoding="utf-8")
    res = vres.extract_static_streams(html, base_url="https://missav.ws/hmn-916-chinese-subtitle")
    assert res is not None
    assert res.url == "https://c.surrit.com/96dd8eee-8b1e-4e36-9b71-d976e21c7eda/playlist.m3u8"
    assert res.is_hls is True
    cand_urls = [c.url for c in res.candidates]
    assert "https://c.surrit.com/96dd8eee-8b1e-4e36-9b71-d976e21c7eda/playlist.m3u8" in cand_urls
    assert "https://c.surrit.com/96dd8eee-8b1e-4e36-9b71-d976e21c7eda/720p/video.m3u8" in cand_urls
    assert res.headers["Referer"] == "https://missav.ws/hmn-916-chinese-subtitle"
    assert res.headers["Origin"] == "https://missav.ws"
    assert res.code == "HMN-916"


def test_extract_static_streams_multiple_formats_and_ad_rejection() -> None:
    # 1. player_aaaa encrypt=2 (base64 + urlencoded) + ad URL rejection
    stream_url = "https://cdn.example.org/hls/movie/index.m3u8"
    enc_b64 = base64.b64encode(quote(stream_url, safe="").encode("utf-8")).decode("ascii")
    html_player = f"""
    <script>
      var adVideo = "https://ads.exoclick.com/promo/ad.mp4";
      var promo = "https://cdn.myavlive.com/live/clip.m3u8";
      var player_aaaa = {{"encrypt": 2, "url": "{enc_b64}"}};
    </script>
    """
    r1 = vres.extract_static_streams(html_player, base_url="https://site.example.org/play/1")
    assert r1 is not None
    assert r1.url == stream_url
    assert all("exoclick" not in c.url and "myavlive" not in c.url for c in r1.candidates)

    # 2. __NEXT_DATA__ + <track> subtitle + preview separation
    html_next = """
    <video>
      <source src="https://cdn.example.org/clips/preview.mp4" />
      <track kind="subtitles" srclang="zh" label="中文字幕" src="/subs/zh.vtt" />
    </video>
    <script id="__NEXT_DATA__" type="application/json">
      {"props": {"video": {"hls": "https://cdn.example.org/vod/1080p/video.m3u8"}}}
    </script>
    """
    r2 = vres.extract_static_streams(html_next, base_url="https://site.example.org/v/2")
    assert r2 is not None
    assert r2.url == "https://cdn.example.org/vod/1080p/video.m3u8"
    assert r2.preview_url == "https://cdn.example.org/clips/preview.mp4"
    assert len(r2.subtitles) == 1
    assert r2.subtitles[0].url == "https://site.example.org/subs/zh.vtt"

    # 3. strencode2 URL-encoded <source>
    encoded_src = quote("<source src='https://cdn.example.org/v/720p.mp4' type='video/mp4'>")
    html_strenc = f'<script>document.write(strencode2("{encoded_src}"));</script>'
    r3 = vres.extract_static_streams(html_strenc, base_url="https://site.example.org/v/3")
    assert r3 is not None
    assert r3.url == "https://cdn.example.org/v/720p.mp4"
    assert r3.is_hls is False

    # 4. Preview-only page must NOT be mistaken for a full playback stream
    html_preview_only = '<video src="https://cdn.example.org/sample/preview.mp4"></video>'
    assert vres.extract_static_streams(html_preview_only, base_url="https://site.example.org/v/4") is None

    # 5. Bare relative CDN paths in __NEXT_DATA__ (e.g. avple play="hls/<id>/playlist.m3u8") must be ignored
    html_rel_next = (
        '<script id="__NEXT_DATA__" type="application/json">'
        '{"props":{"pageProps":{"video":{"play":"hls/6b0ec04ec0f4347f65a0a77b/playlist.m3u8"}}}}'
        "</script>"
    )
    assert vres.extract_static_streams(html_rel_next, base_url="https://avple.tv/video/113752400357743") is None


def test_ad_blocklist_matching() -> None:
    assert vres.is_blocked_ad_url("https://www.googletagmanager.com/gtm.js")
    assert vres.is_blocked_ad_url("https://syndication.realsrv.com/splash.php")
    assert vres.is_blocked_ad_url("https://a.magsrv.com/ad-provider.js")
    assert vres.is_blocked_ad_url("https://gajukogyxywahu.com/pop.js")
    assert vres.is_blocked_ad_url("https://sub.myavlive.com/banner")
    assert vres.is_blocked_ad_url("https://go.stripchat.com/cam")
    assert not vres.is_blocked_ad_url("https://c.surrit.com/abc/playlist.m3u8")
    assert not vres.is_blocked_ad_url("https://d.surrit.com/abc/cover-t.jpg")


# ---------------------------------------------------------------------- Async resolver & loader (Lite / offline)
def _spin_until(qapp: QApplication, predicate, timeout_s: float = 4.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        qapp.processEvents()
        if predicate():
            return True
        time.sleep(0.02)
    return bool(predicate())


def test_stream_resolver_tier1_and_lite_failure(qapp, monkeypatch) -> None:
    monkeypatch.setattr(vres, "webengine_available", lambda: False)
    resolver = vres.VhubStreamResolver()
    resolved_events: list[tuple[str, vm.VhubStreamResult]] = []
    failed_events: list[tuple[str, str]] = []
    resolver.resolved.connect(lambda rid, res: resolved_events.append((rid, res)))
    resolver.failed.connect(lambda rid, msg: failed_events.append((rid, msg)))

    try:
        # 1. Tier-1 direct URL succeeds off-thread
        direct_item = vm.VhubVideoItem(
            site_key="vod_demo",
            video_id="100",
            title="Direct HLS",
            url="https://vod.example.org/detail/100",
            cover_url="https://vod.example.org/pic/100.jpg",
            direct_play_url="https://cdn.example.org/100/index.m3u8",
        )
        adapter = MacCmsVodAdapter(key="vod_demo", title="Demo", api_url="https://vod.example.org/api.php/provide/vod/")
        rid1 = resolver.resolve_async(direct_item, adapter=adapter)
        assert _spin_until(qapp, lambda: len(resolved_events) == 1)
        assert resolved_events[0][0] == rid1
        assert resolved_events[0][1].url == "https://cdn.example.org/100/index.m3u8"

        # 2. Challenge on Lite emits clean failure (never imports QtWebEngine)
        class _ChallengeAdapter(vm.VhubSiteAdapter):
            key = "cf_site"
            title = "CF Site"
            mirrors = ("https://cf.example.org",)

            def resolve_stream_static(self, item, *, session=None, cookies=None, stop=None):
                raise vm.VhubChallengeError("cf", url=item.url, kind="cloudflare")

        cf_item = vm.VhubVideoItem(
            site_key="cf_site",
            video_id="2",
            title="CF Video",
            url="https://cf.example.org/v/2",
            cover_url="https://cf.example.org/c/2.jpg",
        )
        rid2 = resolver.resolve_async(cf_item, adapter=_ChallengeAdapter())
        assert _spin_until(qapp, lambda: len(failed_events) == 1)
        assert failed_events[0][0] == rid2
        assert "Lite" in failed_events[0][1]
    finally:
        resolver.shutdown()

    assert "PySide6.QtWebEngineCore" not in sys.modules
    assert "PySide6.QtWebEngineWidgets" not in sys.modules


def test_catalog_loader_static_and_lite_webengine_fallback(qapp, monkeypatch) -> None:
    monkeypatch.setattr(vres, "webengine_available", lambda: False)
    loader = vres.VhubCatalogLoader()
    loaded_events: list[tuple[str, vm.VhubCatalogPage]] = []
    failed_events: list[tuple[str, str]] = []
    loader.loaded.connect(lambda rid, page: loaded_events.append((rid, page)))
    loader.failed.connect(lambda rid, msg: failed_events.append((rid, msg)))

    try:
        class _StaticAdapter(vm.VhubSiteAdapter):
            key = "static_demo"
            title = "Static Demo"
            mirrors = ("https://static.example.org",)
            requires_webengine_catalog = False

            def fetch_catalog(self, category="", page=1, *, query="", session=None, cookies=None, stop=None):
                it = vm.VhubVideoItem(
                    site_key=self.key,
                    video_id="1",
                    title="Static Item",
                    url="https://static.example.org/v/1",
                    cover_url="https://static.example.org/c/1.jpg",
                )
                return vm.VhubCatalogPage(site_key=self.key, items=(it,), page=page, has_next=True)

        rid1 = loader.load_async(_StaticAdapter(), page=1)
        assert _spin_until(qapp, lambda: len(loaded_events) == 1)
        assert loaded_events[0][0] == rid1
        assert len(loaded_events[0][1].items) == 1

        class _WebEngineOnlyAdapter(vm.VhubSiteAdapter):
            key = "we_only"
            title = "WE Only"
            mirrors = ("https://we.example.org",)
            requires_webengine_catalog = True

        # Deferred failure: must NOT fire before load_async returns req_id!
        rid2 = loader.load_async(_WebEngineOnlyAdapter(), page=1)
        assert failed_events == []
        assert _spin_until(qapp, lambda: len(failed_events) == 1)
        assert failed_events[0][0] == rid2
        assert "Lite" in failed_events[0][1]
    finally:
        loader.shutdown()

    assert "PySide6.QtWebEngineCore" not in sys.modules
    assert "PySide6.QtWebEngineWidgets" not in sys.modules


# ---------------------------------------------------------------------- Registry, health tracker & cover loader
def test_site_health_tracker_failover_and_latency() -> None:
    tracker = vr.SiteHealthTracker()
    mirrors = ("https://m1.example.org", "https://m2.example.org", "https://m3.example.org")
    assert tracker.best_mirror("demo", mirrors) == "https://m1.example.org"

    tracker.record_failure("demo", "https://m1.example.org", "timeout")
    tracker.record_failure("demo", "https://m1.example.org", "timeout")
    tracker.record_success("demo", "https://m2.example.org", 180)
    tracker.record_success("demo", "https://m3.example.org", 90)
    assert tracker.ordered_mirrors("demo", mirrors) == [
        "https://m3.example.org",
        "https://m2.example.org",
        "https://m1.example.org",
    ]
    assert tracker.latency_ms("demo") == 90
    tracker.reset("demo")
    assert tracker.latency_ms("demo") is None


EXPECTED_ACTIVE_KEYS = (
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
EXPECTED_WEBENGINE_KEYS = frozenset({"jable", "avple"})
EXPECTED_ARCHIVED_KEYS = frozenset(
    {"av91", "dsp91", "insav", "mmav", "yhub", "mdtv", "djr", "aijav", "one", "txvlog"}
)


def test_registry_all_28_builtin_adapters_and_lite_filtering() -> None:
    active_full = vr.active_sources(lite_mode=False)
    full_keys = tuple(s.key for s in active_full)
    assert full_keys[: len(EXPECTED_ACTIVE_KEYS)] == EXPECTED_ACTIVE_KEYS
    assert set(EXPECTED_ACTIVE_KEYS).issubset(full_keys)
    assert len(active_full) == 60
    assert all(s.enabled and s.kind != "archived_legacy" for s in active_full)

    # Every built-in adapter loads cleanly via get_adapter(key)
    for key in full_keys:
        adapter = vr.get_adapter(key)
        assert adapter is not None, f"missing adapter for {key}"
        assert adapter.key == key
        assert adapter.active_base.startswith(("http://", "https://")), key

    # Lite mode returns 58 static sources (excluding WebEngine-only jable & avple)
    active_lite = vr.active_sources(lite_mode=True)
    assert len(active_lite) == 58
    assert all(not s.requires_webengine for s in active_lite)
    assert {s.key for s in active_full if s.requires_webengine} == EXPECTED_WEBENGINE_KEYS
    assert {s.key for s in active_lite} == set(full_keys) - EXPECTED_WEBENGINE_KEYS

    # Add custom MacCMS VOD JSON source -> visible in BOTH Full and Lite!
    entry = vr.add_custom_source("测试片库", "https://vod.example.org/api.php/provide/vod/")
    assert entry.kind == "custom_maccms"
    assert entry.requires_webengine is False
    assert isinstance(vr.get_adapter(entry.key), MacCmsVodAdapter)

    # Add custom HTML web source
    web_entry = vr.add_custom_source("测试网页", "https://videos.example.org/list")
    assert web_entry.kind == "custom_web"
    assert isinstance(vr.get_adapter(web_entry.key), GenericWebSiteAdapter)

    # Reload from disk preserves custom sources and toggles
    vr.set_source_enabled("missav", False)
    vr.reload_registry()
    assert all(s.key != "missav" for s in vr.active_sources(lite_mode=False))
    assert any(s.key == entry.key for s in vr.active_sources(lite_mode=True))

    # all_manageable_sources exposes disabled built-ins + customs + exact 10 archived_legacy entries
    all_src = vr.all_manageable_sources()
    archived = [s for s in all_src if s.kind == "archived_legacy"]
    assert {s.key for s in archived} == EXPECTED_ARCHIVED_KEYS
    assert all(not s.enabled and s.entry_url == "" and s.reason for s in archived)
    assert any(s.key == "missav" and not s.enabled for s in all_src)

    # Cannot enable archived_legacy without binding a URL
    with pytest.raises(ValueError):
        vr.set_source_enabled("yhub", True)
    with pytest.raises(ValueError):
        vr.set_source_enabled("insav", True)

    # Reviving archived key with valid URL works, while forbidden URLs are rejected
    revived = vr.add_custom_source("InsAV 公开镜像", "https://insav.example.org/videos", key="insav")
    assert revived.key == "insav" and revived.enabled is True
    assert vr.remove_custom_source("insav") is True

    with pytest.raises(ValueError):
        vr.add_custom_source("Bad IG", "https://instagram.com/reel/1")
    with pytest.raises(ValueError):
        vr.add_custom_source("Bad SSRF", "http://127.0.0.1:8080/api.php/provide/vod/")
    with pytest.raises(ValueError):
        vr.add_custom_source("Bad Token", "https://51cg1.com/api.php/provide/vod/")

    assert vr.remove_custom_source(entry.key) is True
    assert vr.remove_custom_source("missav") is False  # built-in cannot be removed


class _FakeResp:
    def __init__(self, body: bytes, status_code: int = 200, url: str = "") -> None:
        self._body = body
        self.status_code = status_code
        self.url = url

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def iter_content(self, chunk_size: int = 65536):
        yield self._body

    def close(self) -> None:
        pass


class _FakeSession:
    def __init__(self, handler) -> None:
        self._handler = handler
        self.calls: list[tuple[str, dict]] = []

    def get(self, url: str, *, headers=None, timeout=None, stream=True, allow_redirects=True):
        self.calls.append((url, dict(headers or {})))
        return self._handler(url)

    def close(self) -> None:
        pass


def test_fetch_cover_bytes_magic_and_guards() -> None:
    for sample in (_JPEG_BYTES, _PNG_BYTES, _WEBP_BYTES, _GIF_BYTES):
        sess = _FakeSession(lambda u, b=sample: _FakeResp(b, 200, u))
        got = vr.fetch_cover_bytes("https://cdn.example.org/cover.img", headers={"Referer": "https://site.example.org/"}, session=sess)
        assert got == sample
        assert sess.calls[0][1]["Referer"] == "https://site.example.org/"

    # Non-image body rejected
    bad_sess = _FakeSession(lambda u: _FakeResp(b"<html>not an image</html>", 200, u))
    with pytest.raises(ValueError):
        vr.fetch_cover_bytes("https://cdn.example.org/fake.jpg", session=bad_sess)

    # Forbidden / SSRF URL rejected before touching session
    with pytest.raises(ValueError):
        vr.fetch_cover_bytes("https://scontent.cdninstagram.com/a.jpg", session=bad_sess)
    with pytest.raises(ValueError):
        vr.fetch_cover_bytes("http://127.0.0.1/cover.jpg", session=bad_sess)


def test_probe_source_latency_offline() -> None:
    entry = vr.add_custom_source("测速源", "https://vod.example.org/api.php/provide/vod/")
    sess_ok = _FakeSession(lambda u: _FakeResp(b'{"code":1,"list":[]}', 200, u))
    ok, ms, msg = vr.probe_source_latency(entry.key, session=sess_ok)
    assert ok is True
    assert ms >= 1
    assert msg == "可用"
    assert vr.health_tracker().latency_ms(entry.key) == ms

    # WebEngine site returning CF 403 counts as reachable with verification notice
    class _CfWebEngineAdapter(vm.VhubSiteAdapter):
        key = "test_cf_we"
        title = "CF WE"
        mirrors = ("https://cf-we.example.org",)
        requires_webengine_catalog = True

    vr.register_builtin_adapter(_CfWebEngineAdapter())
    try:
        sess_cf = _FakeSession(lambda u: _FakeResp(b"<title>Just a moment...</title>cloudflare", 403, u))
        ok_cf, _ms_cf, msg_cf = vr.probe_source_latency("test_cf_we", session=sess_cf)
        assert ok_cf is True
        assert "验证" in msg_cf
    finally:
        vr._BUILTIN_REGS.pop("test_cf_we", None)
