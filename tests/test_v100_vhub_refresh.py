"""COZONE v1.0.0 Wave-1 offline gate suite: 6 core Asian vhub adapter mirror refresh & selector hardening.

Strictly 100% offline:
  * Socket/HTTP guard blocks all real network connections during pytest execution.
  * Environment paths and ``SiteHealthTracker`` state are isolated per test under ``tmp_path``.
  * Covers candidate mirror ordering, catalog/stream mirror failover, crisp cover ``Referer``/``Origin``
    headers, and evolved player/HLS/catalog fallback patterns across ``missav``, ``jable``, ``avple``,
    ``njavtv``, ``mw``, and ``p91``.
"""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
from typing import Any
from urllib.parse import quote

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from cozone.core import settings, vhub_models, vhub_registry
from cozone.core.vhub_models import (
    DEFAULT_DESKTOP_UA,
    VhubChallengeError,
    VhubVideoItem,
)
from cozone.core.vhub_sites import avple, jable, missav, mw, njavtv, p91

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "vhub"
CF_CHALLENGE_BYTES = (
    b"<html><head><title>Just a moment...</title></head><body>cf-browser-verification</body></html>"
)


class _OfflineResp:
    """In-memory HTTP response stand-in for mock session failover tests."""

    def __init__(self, body: bytes | str, *, status_code: int = 200, url: str = "") -> None:
        self._body = body.encode("utf-8") if isinstance(body, str) else body
        self.status_code = status_code
        self.url = url
        self.encoding = "utf-8"

    def iter_content(self, chunk_size: int = 65536):
        del chunk_size
        yield self._body

    def close(self) -> None:
        return None


class _RouterSession:
    """Deterministic URL router session recording every attempted URL and header dict."""

    def __init__(self, handler) -> None:
        self._handler = handler
        self.calls: list[tuple[str, dict[str, str]]] = []

    def get(self, url: str, *, headers: dict[str, str] | None = None, **kwargs: Any) -> _OfflineResp:
        del kwargs
        hdrs = dict(headers or {})
        self.calls.append((url, hdrs))
        return self._handler(url, hdrs)

    def close(self) -> None:
        return None


@pytest.fixture(autouse=True)
def _isolated_offline_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Enforce zero real network access and isolate app_dir / SiteHealthTracker state."""
    app_root = tmp_path / "app"
    home_dir = tmp_path / "home"
    temp_dir = tmp_path / "temp"
    for folder in (app_root, home_dir, temp_dir):
        folder.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("APPDATA", str(app_root))
    monkeypatch.setenv("LOCALAPPDATA", str(app_root))
    monkeypatch.setenv("USERPROFILE", str(home_dir))
    monkeypatch.setenv("HOME", str(home_dir))
    monkeypatch.setenv("TEMP", str(temp_dir))
    monkeypatch.setenv("TMP", str(temp_dir))
    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")

    monkeypatch.setattr(settings, "app_dir", lambda: app_root)
    monkeypatch.setattr(vhub_registry, "app_dir", lambda: app_root)

    def _forbid_network(*args: Any, **kwargs: Any):
        raise AssertionError(f"Forbidden real network connection attempted in offline test: {args!r}")

    monkeypatch.setattr(socket, "create_connection", _forbid_network)

    with vhub_models._SETTINGS_CACHE_LOCK:
        vhub_models._SETTINGS_CACHE_KEY = None
        vhub_models._SETTINGS_CACHE_OBJ = None

    vhub_registry.reload_registry()
    vhub_registry.health_tracker().reset()
    try:
        yield app_root
    finally:
        vhub_registry.health_tracker().reset()
        vhub_registry.reload_registry()


def _xor_encode_bytes(text: str, key: str) -> bytes:
    raw = text.encode("utf-8")
    kbytes = [ord(ch) & 0xFF for ch in key]
    return bytes(b ^ kbytes[i % len(kbytes)] for i, b in enumerate(raw))


# ------------------------------------------------------------------ 1. Mirror ordering & primary contracts


def test_all_six_adapters_preserve_primary_contracts_and_order_live_mirrors_first() -> None:
    m_ad = missav.create_adapter()
    j_ad = jable.create_adapter()
    a_ad = avple.create_adapter()
    n_ad = njavtv.create_adapter()
    mw_ad = mw.create_adapter()
    p_ad = p91.create_adapter()

    # Primary mirrors & active_base contracts remain intact
    assert m_ad.mirrors == (
        "https://missav.live",
        "https://missav123.com",
        "https://missav.ws",
        "https://missav.ai",
    )
    assert j_ad.mirrors == ("https://jable.tv",) and j_ad.active_base == "https://jable.tv"
    assert a_ad.mirrors == ("https://avple.tv",) and a_ad.active_base == "https://avple.tv"
    assert n_ad.mirrors == ("https://njavtv.com",) and n_ad.active_base == "https://njavtv.com"
    assert mw_ad.mirrors == ("https://madou.club",) and mw_ad.active_base == "https://madou.club"
    assert p_ad.mirrors == ("https://91porn.com",) and p_ad.active_base == "https://91porn.com"

    # Candidate ordering places verified HTTP-200 static/direct mirrors first
    assert m_ad._ordered_mirrors()[:4] == (
        "https://missav.live",
        "https://missav123.com",
        "https://missav01.com",
        "https://thisav2.com",
    )
    assert m_ad._ordered_mirrors()[4:] == ("https://missav.ws", "https://missav.ai")
    assert j_ad._ordered_mirrors() == ("https://fs1.app", "https://jable.tv")
    assert a_ad._ordered_mirrors() == ("https://avple.app", "https://avple.tv")
    assert n_ad._ordered_mirrors() == (
        "https://njavtv.com",
        "https://missav.live",
        "https://missav01.com",
        "https://missav123.com",
    )
    assert mw_ad._ordered_mirrors() == ("https://madou.club", "https://www.madou.club")
    assert p_ad._ordered_mirrors() == ("https://91porn.com", "https://www.91porn.com")

    # Custom mirror overrides stay isolated from default fallback pools
    for cls in (
        missav.MissAvAdapter,
        jable.JableAdapter,
        avple.AvpleAdapter,
        njavtv.NjavTvAdapter,
        mw.MwAdapter,
        p91.P91Adapter,
    ):
        custom = cls(mirrors=("https://m1.example.org/", "https://m2.example.org/"))
        assert custom.mirrors == ("https://m1.example.org", "https://m2.example.org")
        assert custom._ordered_mirrors() == ("https://m1.example.org", "https://m2.example.org")


# ------------------------------------------------------------------ 2. Crisp cover & stream header contracts


def test_cover_and_stream_headers_crisp_across_all_six_adapters() -> None:
    m_ad = missav.create_adapter()
    n_ad = njavtv.create_adapter()
    mw_ad = mw.create_adapter()
    j_ad = jable.create_adapter()
    a_ad = avple.create_adapter()
    p_ad = p91.create_adapter()

    # MissAV, nJAV.TV, and MW always include crisp Referer + Origin + UA + Accept on cover requests
    m_cov = m_ad.cover_headers("https://d.surrit.com/hmn-916/cover-t.jpg")
    assert m_cov["User-Agent"] == DEFAULT_DESKTOP_UA
    assert m_cov["Referer"] == "https://missav.live/"
    assert m_cov["Origin"] == "https://missav.live"
    m_alt_cov = m_ad.cover_headers("https://missav01.com/static/cover.jpg")
    assert m_alt_cov["Referer"] == "https://missav01.com/"
    assert m_alt_cov["Origin"] == "https://missav01.com"

    n_cov = n_ad.cover_headers("https://d.surrit.com/hmn-916/cover-t.jpg")
    assert n_cov["Referer"] == "https://njavtv.com/"
    assert n_cov["Origin"] == "https://njavtv.com"

    mw_cov = mw_ad.cover_headers("https://www.madou.club/covers/2026/01/demo.jpg")
    assert mw_cov["Referer"] == "https://www.madou.club/"
    assert mw_cov["Origin"] == "https://www.madou.club"

    # Jable, Avple, and P91 keep UA-only on manifest-verified Referer-less CDNs,
    # while attaching crisp Referer + Origin on mirror/hotlink cover hosts!
    assert "Referer" not in j_ad.cover_headers("https://assets-cdn.jable.tv/contents/1/1.jpg")
    j_fs1_cov = j_ad.cover_headers("https://assets.fs1.app/contents/videos_screenshots/63000/1/1.jpg")
    assert j_fs1_cov["Referer"] == "https://fs1.app/"
    assert j_fs1_cov["Origin"] == "https://fs1.app"

    assert "Referer" not in a_ad.cover_headers("https://asserts.avple.tv/file/avple-asserts/1/preview/1.webp")
    a_mirror_cov = a_ad.cover_headers("https://avple.app/uploads/1/cover.webp")
    assert a_mirror_cov["Referer"] == "https://avple.app/"
    assert a_mirror_cov["Origin"] == "https://avple.app"

    assert "Referer" not in p_ad.cover_headers("https://1729130453.rsc.cdn77.org/thumb/1263630.jpg")
    p_mirror_cov = p_ad.cover_headers("https://www.91porn.com/thumb/1263630.jpg")
    assert p_mirror_cov["Referer"] == "https://www.91porn.com/"
    assert p_mirror_cov["Origin"] == "https://www.91porn.com"


# ------------------------------------------------------------------ 3. Mirror failover across all 6 adapters


def test_missav_catalog_and_stream_failover_to_backup_static_mirrors() -> None:
    list_html = (FIXTURES / "missav_list.html").read_bytes()
    detail_html = (FIXTURES / "missav_detail.html").read_bytes()

    def _route(url: str, _hdrs: dict[str, str]) -> _OfflineResp:
        if any(dead in url for dead in ("missav.live", "missav123.com")):
            return _OfflineResp(CF_CHALLENGE_BYTES, status_code=403, url=url)
        if "hmn-916" in url:
            return _OfflineResp(detail_html, status_code=200, url=url)
        return _OfflineResp(list_html, status_code=200, url=url)

    sess = _RouterSession(_route)
    adapter = missav.create_adapter()
    page = adapter.fetch_catalog("chinese-subtitle", page=1, session=sess)
    assert len(page.items) >= 10
    called_urls = [u for u, _ in sess.calls]
    assert called_urls[:3] == [
        "https://missav.live/dm278/chinese-subtitle",
        "https://missav123.com/dm278/chinese-subtitle",
        "https://missav01.com/dm278/chinese-subtitle",
    ]

    item = VhubVideoItem(
        site_key="missav",
        video_id="hmn-916-chinese-subtitle",
        title="HMN-916 Failover",
        url="https://missav.live/hmn-916-chinese-subtitle",
        cover_url="https://d.surrit.com/hmn-916-chinese-subtitle/cover-t.jpg",
    )
    res = adapter.resolve_stream_static(item, session=sess)
    assert res is not None
    assert res.url.endswith("/playlist.m3u8")
    # Stream Referer/Origin rewrites cleanly to the live failover mirror
    assert res.headers["Referer"] == "https://missav01.com/hmn-916-chinese-subtitle"
    assert res.headers["Origin"] == "https://missav01.com"


def test_jable_live_mirror_priority_and_stream_failover_to_fs1() -> None:
    fs1_list = """
    <div class="video-img-box">
      <a href="https://fs1.app/videos/fjin-174/">
        <img data-src="https://assets.fs1.app/contents/videos_screenshots/63000/63727/320x180/1.jpg"
             data-preview="https://assets.fs1.app/contents/videos_screenshots/63000/63727/63727_preview.mp4">
        <div class="absolute-bottom-right"><span class="label">2:05:12</span></div>
      </a>
      <div class="detail"><h6 class="title"><a href="https://fs1.app/videos/fjin-174/">FJIN-174 Sample</a></h6></div>
    </div>
    """
    detail_html = (FIXTURES / "jable_detail.html").read_bytes()

    def _route(url: str, _hdrs: dict[str, str]) -> _OfflineResp:
        if "jable.tv" in url:
            return _OfflineResp(CF_CHALLENGE_BYTES, status_code=403, url=url)
        if "/videos/" in url:
            return _OfflineResp(detail_html, status_code=200, url=url)
        return _OfflineResp(fs1_list, status_code=200, url=url)

    sess = _RouterSession(_route)
    adapter = jable.create_adapter()

    # Catalog fetch hits live mirror https://fs1.app FIRST without wasting a round-trip on jable.tv
    page = adapter.fetch_catalog("latest-updates", page=1, session=sess)
    assert len(page.items) == 1
    assert sess.calls[0][0] == "https://fs1.app/latest-updates/"
    assert page.items[0].video_id == "fjin-174"
    assert page.items[0].cover_headers_dict()["Referer"] == "https://fs1.app/"

    # Detail URL pointing to jable.tv fails over automatically to https://fs1.app/videos/...
    jable_item = VhubVideoItem(
        site_key="jable",
        video_id="dfe-117",
        title="DFE-117",
        url="https://jable.tv/videos/dfe-117/",
        cover_url="",
    )
    res = adapter.resolve_stream_static(jable_item, session=sess)
    assert res is not None
    assert res.is_hls is True
    assert "mushroomtrack.com/hls/" in res.url
    assert [u for u, _ in sess.calls[1:]] == [
        "https://jable.tv/videos/dfe-117/",
        "https://fs1.app/videos/dfe-117/",
    ]


def test_avple_live_mirror_priority_and_stream_failover_to_avple_app() -> None:
    list_html = (FIXTURES / "avple_list.html").read_bytes()
    abs_detail = json.dumps(
        {
            "props": {
                "pageProps": {
                    "instance": {
                        "_id": "153276556856411",
                        "title": "SHKD-396 Mirror Demo",
                        "play": "https://s1.cdnedge.live/hls/6b1049c0dfa77f4ceaf49218/playlist.m3u8",
                        "play_source_type": 14,
                    }
                }
            }
        }
    )
    detail_doc = f'<script id="__NEXT_DATA__" type="application/json">{abs_detail}</script>'

    def _route(url: str, _hdrs: dict[str, str]) -> _OfflineResp:
        if "avple.tv" in url:
            return _OfflineResp(CF_CHALLENGE_BYTES, status_code=403, url=url)
        if "/video/" in url:
            return _OfflineResp(detail_doc, status_code=200, url=url)
        return _OfflineResp(list_html, status_code=200, url=url)

    sess = _RouterSession(_route)
    adapter = avple.create_adapter()

    page = adapter.fetch_catalog("home", page=1, session=sess)
    assert len(page.items) == 87
    assert sess.calls[0][0] == "https://avple.app/"

    tv_item = VhubVideoItem(
        site_key="avple",
        video_id="153276556856411",
        title="SHKD-396 Mirror Demo",
        url="https://avple.tv/video/153276556856411",
        cover_url="",
    )
    res = adapter.resolve_stream_static(tv_item, session=sess)
    assert res is not None
    assert res.url == "https://s1.cdnedge.live/hls/6b1049c0dfa77f4ceaf49218/playlist.m3u8"
    assert [u for u, _ in sess.calls[1:]] == [
        "https://avple.tv/video/153276556856411",
        "https://avple.app/video/153276556856411",
    ]


def test_njavtv_mw_and_p91_catalog_and_stream_mirror_failover() -> None:
    # 1. nJAV.TV failover: njavtv.com -> missav.live on /cn/... routes
    njav_list = (FIXTURES / "njavtv_list.html").read_bytes()
    njav_detail = (FIXTURES / "njavtv_detail.html").read_bytes()

    def _njav_route(url: str, _hdrs: dict[str, str]) -> _OfflineResp:
        if "njavtv.com" in url:
            raise ConnectionError("njavtv.com unreachable")
        if "hmn-916" in url:
            return _OfflineResp(njav_detail, status_code=200, url=url)
        return _OfflineResp(njav_list, status_code=200, url=url)

    n_sess = _RouterSession(_njav_route)
    n_ad = njavtv.create_adapter()
    n_page = n_ad.fetch_catalog("new", page=1, session=n_sess)
    assert len(n_page.items) == 12
    assert [u for u, _ in n_sess.calls] == [
        "https://njavtv.com/cn/new",
        "https://missav.live/cn/new",
    ]
    n_item = VhubVideoItem(
        site_key="njavtv",
        video_id="hmn-916-chinese-subtitle",
        title="HMN-916",
        url="https://njavtv.com/cn/hmn-916-chinese-subtitle",
        cover_url="",
    )
    n_res = n_ad.resolve_stream_static(n_item, session=n_sess)
    assert n_res is not None
    assert n_res.headers["Referer"] == "https://missav.live/"
    assert n_res.headers["Origin"] == "https://missav.live"

    # 2. MW two-hop failover: madou.club (502) -> www.madou.club -> dash.madou.club
    mw_list = (FIXTURES / "mw_list.html").read_bytes()
    mw_detail = (FIXTURES / "mw_detail.html").read_bytes()
    mw_embed = (FIXTURES / "mw_embed.html").read_bytes()

    def _mw_route(url: str, _hdrs: dict[str, str]) -> _OfflineResp:
        if url.startswith("https://madou.club"):
            return _OfflineResp(CF_CHALLENGE_BYTES, status_code=403, url=url)
        if "dash.madou.club/share/" in url:
            return _OfflineResp(mw_embed, status_code=200, url=url)
        if url.endswith(".html"):
            return _OfflineResp(mw_detail, status_code=200, url=url)
        return _OfflineResp(mw_list, status_code=200, url=url)

    mw_sess = _RouterSession(_mw_route)
    mw_ad = mw.create_adapter()
    mw_page = mw_ad.fetch_catalog("latest", page=1, session=mw_sess)
    assert len(mw_page.items) == 19
    assert "MD0362" not in {it.code for it in mw_page.items}
    assert [u for u, _ in mw_sess.calls[:2]] == ["https://madou.club/", "https://www.madou.club/"]

    mw_res = mw_ad.resolve_stream_static(mw_page.items[0], session=mw_sess)
    assert mw_res is not None
    assert "dash.madou.club/videos/" in mw_res.url and "token=" in mw_res.url
    # Hop 2 Referer uses the working www.madou.club mirror URL
    assert mw_sess.calls[-1][1]["Referer"].startswith("https://www.madou.club/")

    # 3. P91 failover: 91porn.com -> www.91porn.com preserving language=cn_CN cookie
    p91_list = (FIXTURES / "p91_list.html").read_bytes()
    p91_detail = (FIXTURES / "p91_detail.html").read_bytes()

    def _p91_route(url: str, _hdrs: dict[str, str]) -> _OfflineResp:
        if url.startswith("https://91porn.com"):
            raise ConnectionError("91porn.com reset")
        if "view_video.php" in url:
            return _OfflineResp(p91_detail, status_code=200, url=url)
        return _OfflineResp(p91_list, status_code=200, url=url)

    p_sess = _RouterSession(_p91_route)
    p_ad = p91.create_adapter()
    p_page = p_ad.fetch_catalog("rf", page=1, session=p_sess)
    assert len(p_page.items) == 24
    assert p_sess.calls[1][0] == "https://www.91porn.com/v.php?category=rf&viewtype=basic&page=1"
    assert "language=cn_CN" in p_sess.calls[1][1].get("Cookie", "")

    p_res = p_ad.resolve_stream_static(p_page.items[0], session=p_sess)
    assert p_res is not None
    assert p_res.url.startswith("https://la.btc620.com//mp43/")
    assert "language=cn_CN" in p_sess.calls[-1][1].get("Cookie", "")

    # 4. All-mirror CF challenge propagates VhubChallengeError cleanly after exhausting fallbacks
    all_cf_sess = _RouterSession(lambda u, _h: _OfflineResp(CF_CHALLENGE_BYTES, status_code=403, url=u))
    for ad in (
        missav.create_adapter(),
        jable.create_adapter(),
        avple.create_adapter(),
        njavtv.create_adapter(),
        mw.create_adapter(),
        p91.create_adapter(),
    ):
        with pytest.raises(VhubChallengeError) as exc_info:
            ad.fetch_catalog(page=1, session=all_cf_sess)
        assert exc_info.value.kind == "cloudflare"


# ------------------------------------------------------------------ 4. Evolved selector & player script fallbacks


def test_missav_and_njavtv_evolved_catalog_and_uuid_atob_stream_fallbacks() -> None:
    # MissAV evolved catalog: group before thumbnail, single quotes, alt before data-original, relative href
    evolved_missav_list = """
    <div class='group thumbnail aspect-w-16'>
      <a href='/dm500/ipzz-888-chinese-subtitle'>
        <video src='https://d.surrit.com/ipzz-888-chinese-subtitle/preview.mp4'></video>
        <img alt='IPZZ-888 Evolved Card' data-original='//d.surrit.com/ipzz-888-chinese-subtitle/cover-t.jpg'>
      </a>
      <span class='bottom-1 left-1'>4K</span>
      <span>01:58:20</span>
      <a class='video-title' href='/dm500/ipzz-888-chinese-subtitle'>IPZZ-888 Evolved Title</a>
    </div>
    """
    m_ad = missav.create_adapter()
    m_page = m_ad.parse_catalog_html(evolved_missav_list, base_url="https://missav01.com/new", page=1)
    assert len(m_page.items) == 1
    assert m_page.items[0].url == "https://missav01.com/dm500/ipzz-888-chinese-subtitle"
    assert m_page.items[0].cover_url == "https://d.surrit.com/ipzz-888-chinese-subtitle/cover-t.jpg"
    assert m_page.items[0].code == "IPZZ-888"
    assert m_page.items[0].badge == "4K"
    assert m_page.items[0].duration == "01:58:20"

    # MissAV evolved stream: template-literal UUID + surrit.com host (no literal .m3u8 string)
    uuid_val = "12345678-9abc-4def-8000-112233445566"
    uuid_script_html = f"""
    <html><body><script>
      const cdnDomain = "surrit.com";
      const videoUuid = "{uuid_val}";
      const playSrc = `https://c.${{cdnDomain}}/${{videoUuid}}/playlist` + ".m3u" + "8";
    </script></body></html>
    """
    m_item = m_page.items[0]
    m_stream = m_ad.parse_stream_html(uuid_script_html, m_item)
    assert m_stream is not None
    assert m_stream.url == f"https://c.surrit.com/{uuid_val}/playlist.m3u8"
    assert m_stream.is_hls is True

    # nJAV.TV evolved catalog (.video-card + srcset + <h3>) & atob(...) base64 HLS stream
    n_ad = njavtv.create_adapter()
    evolved_njav_list = """
    <div class="video-card">
      <a href="/cn/stars-999"><img srcset="https://d.surrit.com/stars-999/cover-t.jpg 1x" alt="STARS-999"></a>
      <h3>STARS-999 Heading Fallback</h3>
      <span>2:10:05</span>
    </div>
    """
    n_page = n_ad.parse_catalog_html(evolved_njav_list, base_url="https://njavtv.com/cn/new", page=1)
    assert len(n_page.items) == 1
    assert n_page.items[0].code == "STARS-999"
    assert n_page.items[0].title == "STARS-999 Heading Fallback"

    b64_hls = base64.b64encode(f"https://c.surrit.com/{uuid_val}/playlist.m3u8".encode("ascii")).decode("ascii")
    n_atob_html = f'<html><body><script>player.load(atob("{b64_hls}"));</script></body></html>'
    n_stream = n_ad.parse_stream_html(n_atob_html, n_page.items[0])
    assert n_stream is not None
    assert n_stream.url == f"https://c.surrit.com/{uuid_val}/playlist.m3u8"


def test_jable_avple_and_mw_evolved_catalog_and_stream_fallbacks() -> None:
    # 1. Jable: <article class="video-item"> + srcset + KVS function/0/ prefix + hls.loadSource
    j_ad = jable.create_adapter()
    j_html = """
    <article class="video-item">
      <a href="/videos/ssis-777/">
        <img src="data:image/gif;base64,R0lGODlhAQABAAAAACw="
             srcset="https://assets.fs1.app/contents/videos_screenshots/77/320x180/1.jpg 1x">
      </a>
      <h5 class="title"><a href="/videos/ssis-777/">SSIS-777 Evolved</a></h5>
    </article>
    """
    j_page = j_ad.parse_catalog_html(j_html, base_url="https://fs1.app/hot/", page=1)
    assert len(j_page.items) == 1
    assert j_page.items[0].video_id == "ssis-777"
    assert j_page.items[0].code == "SSIS-777"

    j_kvs_stream = """
    <html><body><script>
      var flashvars = {
        video_url: 'function/0/https://cdn-02.mushroomtrack.com/hls/tok/1080p.m3u8',
        thumb_url: 'https://cdn-02.mushroomtrack.com/hls/tok/thumbvtt.ts'
      };
    </script></body></html>
    """
    j_res = j_ad.parse_stream_html(j_kvs_stream, j_page.items[0])
    assert j_res is not None
    assert j_res.url == "https://cdn-02.mushroomtrack.com/hls/tok/1080p.m3u8"

    # 2. Avple: App Router RSC __next_f.push catalog + explicit cdn_host + Artplayer fallback
    a_ad = avple.create_adapter()
    rsc_chunk = json.dumps(
        '1:[{"_id":"888001","title":"MIDA-101 RSC Card","img_preview":"https://asserts.avple.tv/888001/1.webp","timeLengh":"95:20","tags":["4K"]}]'
    )
    rsc_html = f"<script>self.__next_f.push([1,{rsc_chunk}])</script>"
    a_page = a_ad.parse_catalog_html(rsc_html, base_url="https://avple.app/", page=1)
    assert len(a_page.items) == 1
    assert a_page.items[0].video_id == "888001"
    assert a_page.items[0].code == "MIDA-101"
    assert a_page.items[0].badge == "4K"

    nd_cdn_host = {
        "props": {
            "pageProps": {
                "instance": {
                    "_id": "888001",
                    "title": "MIDA-101",
                    "cdn_host": "https://edge2.cdnedge.live",
                    "play": "hls/888001/playlist.m3u8",
                }
            }
        }
    }
    a_res = a_ad.parse_stream_html(
        f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(nd_cdn_host)}</script>',
        a_page.items[0],
    )
    assert a_res is not None
    assert a_res.url == "https://edge2.cdnedge.live/hls/888001/playlist.m3u8"

    art_html = '<script>new Artplayer({ container: "#app", url: "https://edge3.cdnedge.live/hls/999/playlist.m3u8" });</script>'
    a_art = a_ad.parse_stream_html(art_html, a_page.items[0])
    assert a_art is not None
    assert a_art.url == "https://edge3.cdnedge.live/hls/999/playlist.m3u8"

    # 3. MW: <div class="video-item"> + non-compliant card rejection + Hop-1/Hop-2 fallbacks
    mw_ad = mw.create_adapter()
    mw_cards_html = """
    <div class="video-item">
      <a href="/md0500-new.html"><img data-original="/covers/2026/05/pic-320x180.webp"></a>
      <h3><a href="/md0500-new.html">MD0500 剧场测试</a></h3>
      <span class="video-duration">41:09</span>
    </div>
    <div class="video-item">
      <a href="/md0501-bad-title.html"><img data-original="/covers/2026/05/bad1.webp"></a>
      <h3><a href="/md0501-bad-title.html">MD0501 针孔偷拍违规片段</a></h3>
    </div>
    <article class="excerpt">
      <a class="thumbnail" href="/md0502-bad-badge.html"><img data-src="/covers/2026/05/bad2.webp"></a>
      <h2><a href="/md0502-bad-badge.html">MD0502 正常标题</a></h2>
      <a rel="category" href="/category/bad">未成年违规分类</a>
    </article>
    """
    mw_page = mw_ad.parse_catalog_html(mw_cards_html, base_url="https://madou.club/", page=1)
    assert len(mw_page.items) == 1
    assert [it.code for it in mw_page.items] == ["MD0500"]
    assert mw_page.items[0].cover_url == "https://madou.club/covers/2026/05/pic.webp"

    hop1_html = '<div class="player-box" data-embed="https://play.madou.club/share/xyz987"></div>'
    assert mw_ad.extract_embed_url(hop1_html, base_url="https://madou.club/md0500-new.html") == (
        "https://play.madou.club/share/xyz987"
    )

    hop2_main = '<script>const main = "/videos/xyz987/index.m3u8"; const token = "jwt_demo";</script>'
    mw_res1 = mw_ad.parse_embed_html(hop2_main, mw_page.items[0], embed_url="https://play.madou.club/share/xyz987")
    assert mw_res1 is not None
    assert mw_res1.url == "https://play.madou.club/videos/xyz987/index.m3u8?token=jwt_demo"

    enc_aaaa = base64.b64encode(quote("https://dash.madou.club/videos/xyz987/index.m3u8?token=t2", safe="").encode()).decode()
    hop2_aaaa = f'<script>var player_aaaa = {{"encrypt": 2, "url": "{enc_aaaa}"}};</script>'
    mw_res2 = mw_ad.parse_embed_html(hop2_aaaa, mw_page.items[0])
    assert mw_res2 is not None
    assert mw_res2.url == "https://dash.madou.club/videos/xyz987/index.m3u8?token=t2"


@pytest.mark.parametrize("mode", [0, 1, 2, 4])
def test_p91_2026_title_loader_modes_and_player_src_fallbacks(mode: int) -> None:
    real_title = "周末约拍高挑模特完整记录"
    xor_key = "k91secret"
    xored = _xor_encode_bytes(real_title, xor_key)

    if mode == 1:
        cipher = xored.hex()
    elif mode == 2:
        cipher = base64.b64encode(xored).decode("ascii")[::-1]
    elif mode == 4:
        cipher = base64.b64encode(xored[::-1]).decode("ascii")
    else:
        cipher = base64.b64encode(xored).decode("ascii")

    # 1. Verify standalone decoder + detail stream integration with variation-selector decoy header
    b64_source = base64.b64encode(
        quote("<source src='https://la.btc620.com/m3u8/9001/9001.m3u8' type='application/x-mpegURL'>").encode("ascii")
    ).decode("ascii")
    html = f"""
    <html><body>
      <div id="videodetails">
        <h4 class="login_register_header">\ufe00\ufe0191porn</h4>
      </div>
      <div id="tl_meta" data-real="{cipher}"></div>
      <script>document.write(strencode2(atob("{b64_source}")));</script>
      <script>
        /* 2026-11-04 title loader */
        (function(){{ var m={mode},id="tl_meta",at="data-real",k="{xor_key}"; }})();
      </script>
    </body></html>
    """
    assert p91.decode_p91_title_loader(html) == real_title

    adapter = p91.create_adapter()
    bare_item = VhubVideoItem(
        site_key="p91",
        video_id="vk9001",
        title="",
        url="https://91porn.com/view_video.php?viewkey=vk9001",
        cover_url="",
    )
    res = adapter.parse_stream_html(html, bare_item)
    assert res is not None
    assert res.url == "https://la.btc620.com/m3u8/9001/9001.m3u8"
    assert res.is_hls is True
    assert res.title == real_title

    # 2. Video.js player.src({src: ...}) fallback while rejecting live ad hosts & preroll ads
    vjs_html = """
    <html><body>
      <video id="player_one"><!-- <source src="https://ccm.91p52.com/358999.mp4"> --></video>
      <script>
        player.preroll({ src: { src: "https://g-br-cdn.kwai.net/bs2/ad-i18n-dsp/ad.mp4" } });
        var adBanner = "https://promo.2wh5tb.com/ad.mp4";
        player.src({ src: "https://la.btc620.com/mp4hd/888888.mp4", type: "video/mp4" });
      </script>
    </body></html>
    """
    res_vjs = adapter.parse_stream_html(vjs_html, bare_item)
    assert res_vjs is not None
    assert res_vjs.url == "https://la.btc620.com/mp4hd/888888.mp4"
    assert res_vjs.is_hls is False
    assert all("2wh5tb" not in c.url and "kwai.net" not in c.url for c in res_vjs.candidates)


def test_clean_subprocess_import_zero_qtwebengine() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys\n"
                "from cozone.core.vhub_sites import avple, jable, missav, mw, njavtv, p91\n"
                "for m in (avple, jable, missav, mw, njavtv, p91):\n"
                "    ad = m.create_adapter()\n"
                "    assert ad._ordered_mirrors()\n"
                "assert 'PySide6.QtWebEngineCore' not in sys.modules\n"
                "assert 'PySide6.QtWebEngineWidgets' not in sys.modules\n"
            ),
        ],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert proc.returncode == 0, f"Subprocess import check failed: {proc.stderr}"
