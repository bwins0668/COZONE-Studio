"""COZONE v1.1.7 R11: Fast live HD album cover hydration, quad mosaic, text-free acoustic art & CNHiFi referers."""
from __future__ import annotations

import json
import os
from pathlib import Path
import time
from urllib.parse import parse_qs, urlsplit

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QBuffer, QIODevice, QSize, Qt
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtWidgets import QApplication

from cozone.core import music_artwork as MA
from cozone.core import settings as S
from cozone.core.aggregation_models import CatalogItem
from cozone.core.music_playlists import Playlist
from cozone.gui import music_playlist_loader as MPL


@pytest.fixture(scope="module")
def app() -> QApplication:
    return QApplication.instance() or QApplication([])


def _png_bytes(w: int, h: int, rgb: tuple[int, int, int], alpha: int = 255) -> bytes:
    img = QImage(w, h, QImage.Format.Format_ARGB32)
    img.fill(QColor(rgb[0], rgb[1], rgb[2], alpha))
    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    assert img.save(buf, "PNG")
    return bytes(buf.data())


def _decode_png(raw: bytes) -> QImage:
    assert isinstance(raw, (bytes, bytearray))
    assert raw[:8] == b"\x89PNG\r\n\x1a\n"
    img = QImage()
    assert img.loadFromData(raw)
    assert not img.isNull()
    return img


def _sample_rgb(img: QImage, x: int, y: int) -> tuple[int, int, int]:
    c = img.pixelColor(x, y)
    return (c.red(), c.green(), c.blue())


def _mean_luminance(img: QImage) -> float:
    small = img.scaled(
        32,
        32,
        Qt.AspectRatioMode.IgnoreAspectRatio,
        Qt.TransformationMode.FastTransformation,
    )
    total = 0.0
    n = small.width() * small.height()
    for y in range(small.height()):
        for x in range(small.width()):
            c = small.pixelColor(x, y)
            total += (0.2126 * c.red() + 0.7152 * c.green() + 0.0722 * c.blue()) / 255.0
    return total / max(1, n)


def _wait_until(predicate, timeout: float = 4.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        QApplication.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


# ============================================================================
# 1. resolve_track_cover_fast: Mocked iTunes / Deezer / NetEase / Kuwo + Cache
# ============================================================================


def test_resolve_track_cover_fast_itunes_upgrade_and_ram_disk_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app_root = tmp_path / "r11_cache_itunes"
    app_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(S, "app_dir", lambda: app_root)
    MA.clear_cover_cache()

    calls: list[str] = []

    def _fake_pinned(url: str, **_kw) -> tuple[int, bytes, str]:
        calls.append(url)
        sp = urlsplit(url)
        if sp.hostname == "itunes.apple.com":
            qs = parse_qs(sp.query)
            assert qs.get("entity") == ["song"]
            assert qs.get("limit") == ["3"]
            payload = {
                "resultCount": 1,
                "results": [
                    {
                        "trackName": "大鱼",
                        "artistName": "周深",
                        "collectionName": "大鱼海棠 印象曲",
                        "artworkUrl100": "http://is1-ssl.mzstatic.com/image/thumb/Music125/v4/aa/bb/cc/100x100bb.jpg",
                    }
                ],
            }
            return 200, json.dumps(payload).encode("utf-8"), url
        return 404, b"", url

    monkeypatch.setattr(MA, "_pinned_request", _fake_pinned)

    url1 = MA.resolve_track_cover_fast("大鱼", "周深", source="wy", rid="413812448")
    assert url1 == "https://is1-ssl.mzstatic.com/image/thumb/Music125/v4/aa/bb/cc/600x600bb.jpg"
    assert len(calls) == 1

    # RAM cache hit keyed by normalized (title, artist) regardless of casing/spacing/source/rid
    url2 = MA.resolve_track_cover_fast("  大鱼  ", "  周深 ", source="qq", rid="other")
    assert url2 == url1
    assert len(calls) == 1

    # Disk cache hit after clearing RAM cache -> zero network calls
    MA.clear_cover_cache()
    url3 = MA.resolve_track_cover_fast("大鱼", "周深")
    assert url3 == url1
    assert len(calls) == 1


def test_resolve_track_cover_fast_falls_back_to_deezer_then_netease_and_kuwo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app_root = tmp_path / "r11_cache_fallbacks"
    app_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(S, "app_dir", lambda: app_root)
    MA.clear_cover_cache()

    seen_hosts: list[str] = []

    def _fake_pinned(url: str, **_kw) -> tuple[int, bytes, str]:
        sp = urlsplit(url)
        host = (sp.hostname or "").lower()
        seen_hosts.append(host)
        qs = parse_qs(sp.query)
        q_text = (qs.get("term") or qs.get("q") or qs.get("s") or qs.get("all") or [""])[0]

        if host == "itunes.apple.com":
            return 200, json.dumps({"resultCount": 0, "results": []}).encode("utf-8"), url

        if host == "api.deezer.com":
            assert qs.get("limit") == ["3"]
            if "DeezerHit" in q_text:
                payload = {
                    "data": [
                        {
                            "title": "DeezerHit",
                            "artist": {"name": "NewJeans"},
                            "album": {
                                "title": "OMG",
                                "cover_big": "https://cdn-images.dzcdn.net/images/cover/abc123/500x500-000000-80-0-0.jpg",
                                "cover_xl": "https://cdn-images.dzcdn.net/images/cover/abc123/1000x1000-000000-80-0-0.jpg",
                            },
                        }
                    ]
                }
                return 200, json.dumps(payload).encode("utf-8"), url
            return 200, json.dumps({"data": []}).encode("utf-8"), url

        if host == "music.163.com":
            if "NetEaseHit" in q_text:
                payload = {
                    "result": {
                        "songs": [
                            {
                                "name": "NetEaseHit",
                                "al": {"picUrl": "http://p1.music.126.net/xyz987==/109951169876543210.jpg"},
                            }
                        ]
                    }
                }
                return 200, json.dumps(payload).encode("utf-8"), url
            return 200, json.dumps({"result": {"songs": []}}).encode("utf-8"), url

        if host == "search.kuwo.cn":
            if "KuwoHit" in q_text:
                payload = {
                    "abslist": [
                        {
                            "SONGNAME": "KuwoHit",
                            "ARTIST": "周深",
                            "web_albumpic_short": "120/47/9/33445566.jpg",
                        }
                    ]
                }
                return 200, json.dumps(payload).encode("utf-8"), url
            return 200, json.dumps({"abslist": []}).encode("utf-8"), url

        return 404, b"", url

    monkeypatch.setattr(MA, "_pinned_request", _fake_pinned)

    # 1) iTunes miss -> Deezer cover_xl hit
    dz_url = MA.resolve_track_cover_fast("DeezerHit", "NewJeans")
    assert dz_url == "https://cdn-images.dzcdn.net/images/cover/abc123/1000x1000-000000-80-0-0.jpg"
    assert seen_hosts == ["itunes.apple.com", "api.deezer.com"]

    # 2) iTunes + Deezer miss -> NetEase HD hit
    seen_hosts.clear()
    wy_url = MA.resolve_track_cover_fast("NetEaseHit", "陈奕迅")
    assert wy_url == "https://p1.music.126.net/xyz987==/109951169876543210.jpg?param=500y500"
    assert seen_hosts == ["itunes.apple.com", "api.deezer.com", "music.163.com"]

    # 3) iTunes + Deezer + NetEase miss -> Kuwo short cover upgraded to 500px HTTPS
    seen_hosts.clear()
    kw_url = MA.resolve_track_cover_fast("KuwoHit", "周深")
    assert kw_url == "https://img1.kuwo.cn/star/albumcover/500/47/9/33445566.jpg"
    assert seen_hosts == ["itunes.apple.com", "api.deezer.com", "music.163.com", "search.kuwo.cn"]

    # 4) All endpoints fail / offline -> returns "" cleanly without raising
    monkeypatch.setattr(MA, "_pinned_request", lambda *_a, **_kw: (0, b"", ""))
    assert MA.resolve_track_cover_fast("OfflineTrack", "Nobody") == ""
    assert MA.resolve_track_cover_fast("", "") == ""


@pytest.mark.network
def test_resolve_track_cover_fast_live_sanity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Live network sanity check for 周深 - 大鱼, NewJeans - Ditto, Eagles - Hotel California."""
    app_root = tmp_path / "r11_live_sanity"
    app_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(S, "app_dir", lambda: app_root)
    MA.clear_cover_cache()

    probe_status, _, _ = MA._pinned_request(
        "https://itunes.apple.com/search?term=Eagles+Hotel+California&entity=song&limit=1",
        timeout=2.0,
    )
    if probe_status != 200:
        pytest.skip("Host offline or iTunes Search API unreachable")

    tracks = (
        ("大鱼", "周深"),
        ("Ditto", "NewJeans"),
        ("Hotel California", "Eagles"),
    )
    for title, artist in tracks:
        t0 = time.monotonic()
        url = MA.resolve_track_cover_fast(title, artist, timeout=2.4)
        elapsed = time.monotonic() - t0
        assert url.startswith("https://"), f"Expected live HTTPS cover for {artist} - {title}, got {url!r}"
        assert not MA.is_stale_duplicate_chart_cover(url)
        assert any(
            tok in url for tok in ("600x600", "500x500", "1000x1000", "param=500y500", "mzstatic.com", "dzcdn.net")
        ), f"Expected HD artwork URL for {artist} - {title}, got {url!r}"
        assert elapsed < 3.0

        # Instant cached hit on second call
        t1 = time.monotonic()
        cached_url = MA.resolve_track_cover_fast(title, artist, timeout=2.4)
        assert cached_url == url
        assert (time.monotonic() - t1) < 0.05


# ============================================================================
# 2. generate_textfree_acoustic_artwork: Valid PNG, Dark/Light, Zero Text
# ============================================================================


def test_generate_textfree_acoustic_artwork_valid_png_themes_and_zero_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    draw_text_calls: list[object] = []
    orig_draw_text = QPainter.drawText

    def _forbidden_draw_text(self, *args, **kwargs):
        draw_text_calls.append(args)
        return orig_draw_text(self, *args, **kwargs)

    monkeypatch.setattr(QPainter, "drawText", _forbidden_draw_text)

    dark_raw = MA.generate_textfree_acoustic_artwork("hero_radar_fm", size=320, dark=True)
    light_raw = MA.generate_textfree_acoustic_artwork("hero_radar_fm", size=320, dark=False)
    other_raw = MA.generate_textfree_acoustic_artwork("hero_classical_stage", size=320, dark=True)
    repeat_raw = MA.generate_textfree_acoustic_artwork("hero_radar_fm", size=320, dark=True)

    # Zero drawText calls guarantee no text strings ever appear inside the cover
    assert draw_text_calls == []

    dark_img = _decode_png(dark_raw)
    light_img = _decode_png(light_raw)
    other_img = _decode_png(other_raw)

    assert dark_img.size() == QSize(320, 320)
    assert light_img.size() == QSize(320, 320)
    assert other_img.size() == QSize(320, 320)
    assert MA.is_valid_image_bytes(dark_raw)
    assert MA.is_valid_image_bytes(light_raw)

    assert _mean_luminance(dark_img) < 0.35
    assert _mean_luminance(light_img) > 0.65
    assert dark_raw == repeat_raw
    assert dark_raw != light_raw
    assert dark_raw != other_raw

    # Pure-Python fallback encoder must also produce valid exact-size PNG bytes
    py_dark = MA._render_textfree_acoustic_png_py("py-fallback-seed", side=160, dark=True)
    py_light = MA._render_textfree_acoustic_png_py("py-fallback-seed", side=160, dark=False)
    py_dark_img = _decode_png(py_dark)
    py_light_img = _decode_png(py_light)
    assert py_dark_img.size() == QSize(160, 160)
    assert py_light_img.size() == QSize(160, 160)
    assert _mean_luminance(py_dark_img) < 0.35
    assert _mean_luminance(py_light_img) > 0.65


# ============================================================================
# 3. compose_quad_cover_mosaic (bytes -> 320x320 PNG with 2px hairline gap)
# ============================================================================


def test_compose_quad_cover_mosaic_bytes_2_3_4_and_fallbacks() -> None:
    c_tl = (218, 52, 62)
    c_tr = (42, 182, 98)
    c_bl = (48, 114, 224)
    c_br = (232, 176, 42)
    imgs = [
        _png_bytes(240, 240, c_tl),
        _png_bytes(360, 140, c_tr),  # rectangular wide cover
        _png_bytes(140, 360, c_bl),  # rectangular tall cover
        _png_bytes(240, 240, c_br),
    ]

    # 4 covers -> 4 distinct quadrants + 2px hairline gap at center
    raw4 = MA.compose_quad_cover_mosaic(imgs, size=320)
    img4 = _decode_png(raw4)
    assert img4.size() == QSize(320, 320)
    assert _sample_rgb(img4, 80, 80) == c_tl
    assert _sample_rgb(img4, 240, 80) == c_tr
    assert _sample_rgb(img4, 80, 240) == c_bl
    assert _sample_rgb(img4, 240, 240) == c_br
    assert _sample_rgb(img4, 160, 160) not in {c_tl, c_tr, c_bl, c_br}

    # 2 covers -> diagonal balanced 2x2 mosaic [0, 1, 1, 0]
    raw2 = MA.compose_quad_cover_mosaic(imgs[:2], size=320)
    img2 = _decode_png(raw2)
    assert img2.size() == QSize(320, 320)
    assert _sample_rgb(img2, 80, 80) == c_tl
    assert _sample_rgb(img2, 240, 80) == c_tr
    assert _sample_rgb(img2, 80, 240) == c_tr
    assert _sample_rgb(img2, 240, 240) == c_tl
    assert _sample_rgb(img2, 160, 160) not in {c_tl, c_tr}

    # 3 covers -> balanced 2x2 mosaic [0, 1, 2, 0]
    raw3 = MA.compose_quad_cover_mosaic(imgs[:3], size=320)
    img3 = _decode_png(raw3)
    assert img3.size() == QSize(320, 320)
    assert _sample_rgb(img3, 80, 80) == c_tl
    assert _sample_rgb(img3, 240, 80) == c_tr
    assert _sample_rgb(img3, 80, 240) == c_bl
    assert _sample_rgb(img3, 240, 240) == c_tl

    # 1 valid cover + corrupt bytes skipped -> full-bleed 320x320 PNG
    raw1 = MA.compose_quad_cover_mosaic([b"not-an-image", b"", imgs[0]], size=320)
    img1 = _decode_png(raw1)
    assert img1.size() == QSize(320, 320)
    assert _sample_rgb(img1, 160, 160) == c_tl

    # 0 valid covers -> crisp text-free acoustic artwork fallback 320x320 PNG
    raw0 = MA.compose_quad_cover_mosaic([b"", b"corrupt"], size=320)
    img0 = _decode_png(raw0)
    assert img0.size() == QSize(320, 320)


# ============================================================================
# 4. CNHiFi Referer Handling (cnhifi.com / www.cnhifi.com / hr.cnhifi.net / hires.cnhifi.net)
# ============================================================================


def test_cnhifi_referer_headers_and_cookie_scoping(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app_root = tmp_path / "r11_cnhifi_ref"
    app_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(S, "app_dir", lambda: app_root)
    MA.clear_cover_cache()

    assert MA._referer_for_host("cnhifi.com") == "https://www.cnhifi.com/"
    assert MA._referer_for_host("www.cnhifi.com") == "https://www.cnhifi.com/"
    assert MA._referer_for_host("img.cnhifi.com") == "https://www.cnhifi.com/"
    assert MA._referer_for_host("hr.cnhifi.net") == "https://hr.cnhifi.net/"
    assert MA._referer_for_host("hires.cnhifi.net") == "https://hires.cnhifi.net/"
    assert MA._referer_for_host("cnhires.com") == "https://hires.cnhifi.net/"
    assert MA._referer_for_host("cndsd.com") == "https://hires.cnhifi.net/"
    assert MA._referer_for_host("hires-1317126120.cos.ap-guangzhou.myqcloud.com") == "https://hires.cnhifi.net/"
    assert MA._referer_for_host("example.org") == ""

    # Verify fetch_cnhifi_cover_bytes sends host-appropriate Referer + cookie on www.cnhifi.com & hr.cnhifi.net
    # and NEVER leaks cookies to unrelated hosts.
    cover_png = _png_bytes(64, 64, (80, 140, 210))
    recorded: list[tuple[str, str, str]] = []

    def _fake_pinned(url: str, *, referer=None, cookie_header: str = "", **_kw) -> tuple[int, bytes, str]:
        recorded.append((url, str(referer or ""), str(cookie_header or "")))
        if not cookie_header:
            return 403, b"", url
        return 200, cover_png, url

    monkeypatch.setattr(MA, "_pinned_request", _fake_pinned)

    for target_url, expected_ref in (
        ("https://www.cnhifi.com/upload/album_1.png", "https://www.cnhifi.com/"),
        ("https://hr.cnhifi.net/upload/album_2.png", "https://hr.cnhifi.net/"),
        ("https://hires.cnhifi.net/upload/album_3.png", "https://hires.cnhifi.net/"),
    ):
        recorded.clear()
        got = MA.fetch_cnhifi_cover_bytes(target_url, cookie_header="acc=demo; uid=1")
        assert got == cover_png
        assert any(ref == expected_ref and ck == "acc=demo; uid=1" for _u, ref, ck in recorded)

    recorded.clear()
    blocked = MA.fetch_cnhifi_cover_bytes("https://cdn.example.org/other.png", cookie_header="acc=secret")
    assert blocked == b""
    assert all(ck == "" for _u, _ref, ck in recorded)


# ============================================================================
# 5. music_playlist_loader: Fast Artwork Fallback on Chart Cover Failure / Timeout
# ============================================================================


def test_playlist_cover_hydration_fast_fallback_on_failure_and_timeout(app: QApplication) -> None:
    c1 = _png_bytes(200, 200, (212, 60, 70))
    c2 = _png_bytes(200, 200, (48, 178, 112))
    c3 = _png_bytes(200, 200, (60, 110, 224))
    c4 = _png_bytes(200, 200, (226, 172, 54))

    url_map = {
        "https://is1-ssl.mzstatic.com/image/thumb/Music/v4/1/600x600bb.jpg": c1,
        "https://is1-ssl.mzstatic.com/image/thumb/Music/v4/2/600x600bb.jpg": c2,
        "https://is1-ssl.mzstatic.com/image/thumb/Music/v4/3/600x600bb.jpg": c3,
        "https://is1-ssl.mzstatic.com/image/thumb/Music/v4/4/600x600bb.jpg": c4,
    }
    tracks = [
        CatalogItem("qing_wy", "1", "music", "大鱼", creators=("周深",)),
        CatalogItem("qing_wy", "2", "music", "Ditto", creators=("NewJeans",)),
        CatalogItem("qing_wy", "3", "music", "Hotel California", creators=("Eagles",)),
        CatalogItem("qing_wy", "4", "music", "七里香", creators=("周杰伦",)),
    ]
    resolved_by_title = {
        "大鱼": "https://is1-ssl.mzstatic.com/image/thumb/Music/v4/1/600x600bb.jpg",
        "Ditto": "https://is1-ssl.mzstatic.com/image/thumb/Music/v4/2/600x600bb.jpg",
        "Hotel California": "https://is1-ssl.mzstatic.com/image/thumb/Music/v4/3/600x600bb.jpg",
        "七里香": "https://is1-ssl.mzstatic.com/image/thumb/Music/v4/4/600x600bb.jpg",
    }

    def _flaky_fetcher(url: str, *, timeout: float = 2.0, proxy=None) -> bytes:
        _ = (timeout, proxy)
        if "slow-chart.example.org" in url:
            raise TimeoutError("chart cover timed out")
        return url_map.get(url, b"")

    def _fast_resolver(title: str, artist: str = "", album: str = "", **_kw) -> str:
        _ = (artist, album)
        return resolved_by_title.get(title, "")

    # 1) Primary chart cover times out -> falls back cleanly to 2x2 quad mosaic from fast track resolvers
    raw_mosaic = MPL.hydrate_playlist_cover_bytes(
        "https://slow-chart.example.org/chart_banner.jpg",
        tracks=tracks,
        seed_key="hot-chart",
        size=320,
        cover_fetcher=_flaky_fetcher,
        cover_resolver=_fast_resolver,
    )
    img_m = _decode_png(raw_mosaic)
    assert img_m.size() == QSize(320, 320)
    assert _sample_rgb(img_m, 80, 80) == (212, 60, 70)
    assert _sample_rgb(img_m, 240, 80) == (48, 178, 112)
    assert _sample_rgb(img_m, 80, 240) == (60, 110, 224)
    assert _sample_rgb(img_m, 240, 240) == (226, 172, 54)

    # 2) Everything fails / times out -> falls back gracefully to text-free acoustic artwork QPixmap
    pix_fb = MPL.hydrate_playlist_cover_pixmap(
        "https://y.gtimg.cn/music/photo_new/T003R300x300M000002tLtYc18Oqpk.jpg",
        tracks=tracks,
        seed_key="offline-radar",
        size=320,
        dark=True,
        cover_fetcher=lambda *_a, **_kw: (_ for _ in ()).throw(TimeoutError("offline")),
        cover_resolver=lambda *_a, **_kw: "",
    )
    assert not pix_fb.isNull()
    assert pix_fb.size() == QSize(320, 320)

    # 3) PlaylistLoader hydrates missing/stale chart cover via fast cover_resolver & survives resolver timeout
    stale_pl = Playlist(
        "tx",
        "playlist",
        "9001",
        "热歌榜",
        "官方",
        "https://y.gtimg.cn/music/photo_new/T003R300x300M000002tLtYc18Oqpk.jpg",
        "",
        1,
        (CatalogItem("qing_wy", "1", "music", "大鱼", creators=("周深",)),),
    )
    loader_ok = MPL.PlaylistLoader(
        fetcher=lambda _text, **_kw: stale_pl,
        cover_resolver=_fast_resolver,
        hydrate_cover=True,
    )
    got_ok: list[Playlist] = []
    loader_ok.loaded.connect(lambda _req, res: got_ok.append(res))
    loader_ok.load("qq:9001")
    assert _wait_until(lambda: bool(got_ok))
    assert got_ok[0].cover_url == "https://is1-ssl.mzstatic.com/image/thumb/Music/v4/1/600x600bb.jpg"
    loader_ok.close()

    loader_timeout = MPL.PlaylistLoader(
        fetcher=lambda _text, **_kw: stale_pl,
        cover_resolver=lambda *_a, **_kw: (_ for _ in ()).throw(TimeoutError("cover timeout")),
        hydrate_cover=True,
    )
    got_to: list[Playlist] = []
    loader_timeout.loaded.connect(lambda _req, res: got_to.append(res))
    loader_timeout.load("qq:9001")
    assert _wait_until(lambda: bool(got_to))
    assert got_to[0].track_count == 1
    loader_timeout.close()

    # 4) Public exports contract check
    for name in (
        "resolve_track_cover_fast",
        "generate_textfree_acoustic_artwork",
        "compose_quad_cover_mosaic",
    ):
        assert name in MA.__all__
    for name in (
        "hydrate_playlist_cover_bytes",
        "hydrate_playlist_cover_pixmap",
        "generate_textfree_chart_cover",
        "compose_quad_cover_mosaic",
        "PlaylistLoader",
    ):
        assert name in MPL.__all__
