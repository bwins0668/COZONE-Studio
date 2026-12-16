"""COZONE v1.1.6 M20: HD artwork URL upgrader, stale cover guard, ambient RGB, 2x2 mosaic & editorial covers."""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QBuffer, QIODevice, QSize, Qt
from PySide6.QtGui import QColor, QImage, QPainter, QPixmap
from PySide6.QtWidgets import QApplication

from cozone.core import music_artwork as MA
from cozone.gui import music_playlist_loader as MPL


@pytest.fixture(scope="module")
def app() -> QApplication:
    return QApplication.instance() or QApplication([])


def _solid_pixmap(w: int, h: int, rgb: tuple[int, int, int], alpha: int = 255) -> QPixmap:
    img = QImage(w, h, QImage.Format.Format_ARGB32)
    img.fill(QColor(rgb[0], rgb[1], rgb[2], alpha))
    return QPixmap.fromImage(img)


def _solid_png_bytes(w: int, h: int, rgb: tuple[int, int, int], alpha: int = 255) -> bytes:
    img = QImage(w, h, QImage.Format.Format_ARGB32)
    img.fill(QColor(rgb[0], rgb[1], rgb[2], alpha))
    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    assert img.save(buf, "PNG")
    return bytes(buf.data())


def _sample_rgb(pix: QPixmap, x: int, y: int) -> tuple[int, int, int, int]:
    c = pix.toImage().pixelColor(x, y)
    return (c.red(), c.green(), c.blue(), c.alpha())


def _mean_luminance(pix: QPixmap) -> float:
    img = pix.toImage().scaled(32, 32, Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.FastTransformation)
    total = 0.0
    n = img.width() * img.height()
    for y in range(img.height()):
        for x in range(img.width()):
            c = img.pixelColor(x, y)
            total += (0.2126 * c.red() + 0.7152 * c.green() + 0.0722 * c.blue()) / 255.0
    return total / max(1, n)


def _pixmap_bytes_hash(pix: QPixmap) -> bytes:
    img = pix.toImage().convertToFormat(QImage.Format.Format_RGBA8888)
    return img.constBits().tobytes()


# ============================================================================
# 1. HD Artwork URL Upgrading (QQ / NetEase / iTunes / Deezer / SSRF)
# ============================================================================


def test_upgrade_artwork_url_hd_qq_r300_to_r500_and_r800() -> None:
    qq_300 = "http://y.gtimg.cn/music/photo_new/T002R300x300M0000039MnYb0qxYhV.jpg"
    res_500 = MA.upgrade_artwork_url_hd(qq_300, prefer_size=500)
    assert res_500 == (
        "https://y.gtimg.cn/music/photo_new/T002R500x500M0000039MnYb0qxYhV.jpg",
        "https://y.gtimg.cn/music/photo_new/T002R300x300M0000039MnYb0qxYhV.jpg",
    )

    res_800 = MA.upgrade_artwork_url_hd(qq_300, prefer_size=800)
    assert res_800 == (
        "https://y.gtimg.cn/music/photo_new/T002R800x800M0000039MnYb0qxYhV.jpg",
        "https://y.gtimg.cn/music/photo_new/T002R500x500M0000039MnYb0qxYhV.jpg",
    )

    # Never downgrade an already-800x800 QQ album cover
    qq_800 = "//y.gtimg.cn/music/photo_new/T002R800x800M0000039MnYb0qxYhV.jpg"
    res_keep = MA.upgrade_artwork_url_hd(qq_800, prefer_size=500)
    assert res_keep[0] == "https://y.gtimg.cn/music/photo_new/T002R800x800M0000039MnYb0qxYhV.jpg"
    assert res_keep[1] == "https://y.gtimg.cn/music/photo_new/T002R500x500M0000039MnYb0qxYhV.jpg"

    # y.qq.com album cover URL also upgrades cleanly
    yqq = "https://y.qq.com/music/photo_new/T002R300x300M000002eFUFm2XYZ7z.jpg"
    assert MA.upgrade_artwork_url_hd(yqq)[0].endswith("T002R500x500M000002eFUFm2XYZ7z.jpg")


def test_upgrade_artwork_url_hd_netease_param_and_fallback() -> None:
    ne_bare = "http://p1.music.126.net/abcDEF123==/109951169876543210.jpg"
    res_bare = MA.upgrade_artwork_url_hd(ne_bare, prefer_size=500)
    assert res_bare == (
        "https://p1.music.126.net/abcDEF123==/109951169876543210.jpg?param=500y500",
        "https://p1.music.126.net/abcDEF123==/109951169876543210.jpg",
    )

    ne_small = "https://p2.music.126.net/xyz987==/109951169876543211.jpg?param=130y130"
    res_small = MA.upgrade_artwork_url_hd(ne_small, prefer_size=500)
    assert res_small == (
        "https://p2.music.126.net/xyz987==/109951169876543211.jpg?param=500y500",
        "https://p2.music.126.net/xyz987==/109951169876543211.jpg?param=130y130",
    )

    res_800 = MA.upgrade_artwork_url_hd(ne_small, prefer_size=800)
    assert res_800[0].endswith("?param=800y800")
    assert res_800[1] == ne_small


def test_upgrade_artwork_url_hd_itunes_600x600bb_and_deezer() -> None:
    it_100 = "http://is1-ssl.mzstatic.com/image/thumb/Music126/v4/aa/bb/cc/100x100bb.jpg"
    res_it = MA.upgrade_artwork_url_hd(it_100, prefer_size=500)
    assert res_it == (
        "https://is1-ssl.mzstatic.com/image/thumb/Music126/v4/aa/bb/cc/600x600bb.jpg",
        "https://is1-ssl.mzstatic.com/image/thumb/Music126/v4/aa/bb/cc/100x100bb.jpg",
    )

    res_it_800 = MA.upgrade_artwork_url_hd(it_100, prefer_size=800)
    assert res_it_800 == (
        "https://is1-ssl.mzstatic.com/image/thumb/Music126/v4/aa/bb/cc/800x800bb.jpg",
        "https://is1-ssl.mzstatic.com/image/thumb/Music126/v4/aa/bb/cc/600x600bb.jpg",
    )

    dz_250 = "http://e-cdns-images.dzcdn.net/images/cover/abcdef123456/250x250-000000-80-0-0.jpg"
    res_dz = MA.upgrade_artwork_url_hd(dz_250, prefer_size=500)
    assert res_dz[0].endswith("/500x500-000000-80-0-0.jpg")
    assert res_dz[1].endswith("/250x250-000000-80-0-0.jpg")


def test_upgrade_artwork_url_hd_rejects_private_ssrf_and_invalid() -> None:
    assert MA.upgrade_artwork_url_hd("") == ()
    assert MA.upgrade_artwork_url_hd("   ") == ()
    assert MA.upgrade_artwork_url_hd("http://127.0.0.1/cover.jpg") == ()
    assert MA.upgrade_artwork_url_hd("http://192.168.1.5/cover.jpg") == ()
    assert MA.upgrade_artwork_url_hd("file:///C:/Windows/win.ini") == ()
    assert MA.upgrade_artwork_url_hd("javascript:alert(1)") == ()


# ============================================================================
# 2. Stale / Duplicate Chart Cover Detection
# ============================================================================


def test_stale_duplicate_chart_cover_detection_rejects_legacy_qq_and_placeholders() -> None:
    stale_urls = (
        "https://y.gtimg.cn/music/photo_new/T003R300x300M000002tLtYc18Oqpk.jpg",
        "https://y.gtimg.cn/music/photo_new/T003R300x300M000004HBYNq1hWyog.jpg",
        "https://y.gtimg.cn/music/photo_new/T003R500x500M000003YNxlZ1Pgesz.jpg",
        "https://y.qq.com/music/common/upload/iphone_order_channel/toplist_59_300_2612.jpg",
        "https://y.gtimg.cn/music/photo_new/T002R300x300M000.jpg",
        "https://y.gtimg.cn/music/photo_new/T002R300x300M000000000000000.jpg",
        "https://y.gtimg.cn/mediastyle/global/img/album_300.png",
        "https://p1.music.126.net/6y-UleORITEDbvrOLV0Q8A==/109951162868128395.jpg",
        "https://s2.music.126.net/style/web2/img/default/default_album.jpg",
        "https://p2.music.126.net/x/0.jpg",
        "https://cdn.example.test/images/default_cover.jpg",
        "https://cdn.example.test/images/no_pic.png",
        "https://cdn.example.test/404.jpg",
    )
    for bad in stale_urls:
        assert MA.is_stale_duplicate_chart_cover(bad) is True, f"Expected stale: {bad}"
        assert MA.upgrade_artwork_url_hd(bad) == (), f"Expected HD upgrader rejection: {bad}"

    valid_urls = (
        "https://y.gtimg.cn/music/photo_new/T002R300x300M0000039MnYb0qxYhV.jpg",
        "https://p1.music.126.net/abcDEF123==/109951169876543210.jpg",
        "https://is1-ssl.mzstatic.com/image/thumb/Music126/v4/aa/bb/cc/600x600bb.jpg",
        "https://e-cdns-images.dzcdn.net/images/cover/abcdef/500x500-000000-80-0-0.jpg",
        "https://example.org/0.jpg",
        "",
    )
    for good in valid_urls:
        assert MA.is_stale_duplicate_chart_cover(good) is False, f"Unexpected stale flag: {good}"


# ============================================================================
# 3. Dominant Ambient RGB Extraction
# ============================================================================


def test_extract_dominant_ambient_rgb_solid_bytes_qimage_and_qpixmap(app: QApplication) -> None:
    target = (212, 54, 78)
    raw_png = _solid_png_bytes(120, 120, target)
    assert MA.extract_dominant_ambient_rgb(raw_png) == target

    img = QImage(96, 96, QImage.Format.Format_ARGB32)
    img.fill(QColor(34, 168, 122))
    assert MA.extract_dominant_ambient_rgb(img) == (34, 168, 122)

    pix = _solid_pixmap(80, 80, (48, 92, 210))
    assert MA.extract_dominant_ambient_rgb(pix) == (48, 92, 210)


def test_extract_dominant_ambient_rgb_prefers_chromatic_accent_over_white_frame() -> None:
    img = QImage(100, 100, QImage.Format.Format_ARGB32)
    img.fill(QColor(250, 250, 250))
    p = QPainter(img)
    p.fillRect(30, 30, 40, 40, QColor(32, 118, 224))
    p.end()

    r, g, b = MA.extract_dominant_ambient_rgb(img)
    assert b > 180 and b > r + 100 and b > g + 40


def test_extract_dominant_ambient_rgb_safe_on_grayscale_transparent_and_corrupt() -> None:
    # Pure grayscale returns accurate neutral gray without crashing
    gray = _solid_png_bytes(64, 64, (124, 124, 124))
    assert MA.extract_dominant_ambient_rgb(gray) == (124, 124, 124)

    # Pure black / white stay within 0..255
    assert MA.extract_dominant_ambient_rgb(_solid_png_bytes(32, 32, (0, 0, 0))) == (0, 0, 0)
    assert MA.extract_dominant_ambient_rgb(_solid_png_bytes(32, 32, (255, 255, 255))) == (255, 255, 255)

    # Fully transparent returns safe neutral fallback
    trans = _solid_png_bytes(48, 48, (255, 0, 0), alpha=0)
    fb = MA.extract_dominant_ambient_rgb(trans)
    assert isinstance(fb, tuple) and len(fb) == 3
    assert all(isinstance(c, int) and 0 <= c <= 255 for c in fb)
    assert fb != (255, 0, 0)

    # Half transparent + half vivid green ignores transparent region
    half = QImage(48, 48, QImage.Format.Format_ARGB32)
    half.fill(QColor(0, 0, 0, 0))
    p = QPainter(half)
    p.fillRect(0, 0, 24, 48, QColor(36, 190, 96, 255))
    p.end()
    assert MA.extract_dominant_ambient_rgb(half) == (36, 190, 96)

    # Corrupt / empty / null / unsupported inputs never raise
    for bad in (None, b"", b"not-an-image", b"\x89PNG\r\n\x1a\ncorrupt", 12345, QImage()):
        rgb = MA.extract_dominant_ambient_rgb(bad)
        assert isinstance(rgb, tuple) and len(rgb) == 3
        assert all(isinstance(c, int) and 0 <= c <= 255 for c in rgb)


# ============================================================================
# 4. Quad 2x2 Album Cover Mosaic Composer
# ============================================================================


def test_compose_quad_cover_mosaic_renders_four_distinct_quadrants(app: QApplication) -> None:
    c_tl = (220, 48, 56)
    c_tr = (42, 184, 96)
    c_bl = (44, 112, 224)
    c_br = (232, 174, 40)
    tiles = [
        _solid_pixmap(240, 240, c_tl),
        _solid_pixmap(240, 240, c_tr),
        _solid_pixmap(240, 240, c_bl),
        _solid_pixmap(240, 240, c_br),
    ]

    mosaic = MPL.compose_quad_cover_mosaic(tiles, size=360, gap=4, radius=16)
    assert not mosaic.isNull()
    assert mosaic.size() == QSize(360, 360)

    # Verify all 4 quadrant centers match their respective tile colors
    assert _sample_rgb(mosaic, 90, 90)[:3] == c_tl
    assert _sample_rgb(mosaic, 270, 90)[:3] == c_tr
    assert _sample_rgb(mosaic, 90, 270)[:3] == c_bl
    assert _sample_rgb(mosaic, 270, 270)[:3] == c_br

    # Rounded corner at (0, 0) must be transparent
    assert _sample_rgb(mosaic, 0, 0)[3] == 0

    # Center separator pixel must differ from all 4 tile colors
    center_rgb = _sample_rgb(mosaic, 180, 180)[:3]
    assert center_rgb not in {c_tl, c_tr, c_bl, c_br}


def test_compose_quad_cover_mosaic_handles_rectangular_aspect_ratios(app: QApplication) -> None:
    # Wide and tall tiles must center-crop cleanly without blank gaps
    tiles = [
        _solid_pixmap(400, 120, (200, 60, 60)),
        _solid_pixmap(120, 400, (60, 200, 60)),
        _solid_pixmap(320, 160, (60, 60, 200)),
        _solid_pixmap(160, 320, (200, 200, 60)),
    ]
    mosaic = MPL.compose_quad_cover_mosaic(tiles, size=300, gap=6, radius=12)
    assert not mosaic.isNull()
    assert mosaic.size() == QSize(300, 300)
    assert _sample_rgb(mosaic, 70, 70)[:3] == (200, 60, 60)
    assert _sample_rgb(mosaic, 230, 70)[:3] == (60, 200, 60)
    assert _sample_rgb(mosaic, 70, 230)[:3] == (60, 60, 200)
    assert _sample_rgb(mosaic, 230, 230)[:3] == (200, 200, 60)


def test_compose_quad_cover_mosaic_one_and_two_pixmaps_pick_sharpest_full_bleed(app: QApplication) -> None:
    single = _solid_pixmap(300, 300, (92, 54, 188))
    out1 = MPL.compose_quad_cover_mosaic([single], size=360, gap=4, radius=16)
    assert not out1.isNull() and out1.size() == QSize(360, 360)
    assert _sample_rgb(out1, 90, 90)[:3] == (92, 54, 188)
    assert _sample_rgb(out1, 270, 270)[:3] == (92, 54, 188)
    assert _sample_rgb(out1, 180, 180)[:3] == (92, 54, 188)

    # Given 2 pixmaps of different sharpness, picks the sharper 500x500 cover full-bleed
    blurry = _solid_pixmap(120, 120, (210, 40, 40))
    sharp = _solid_pixmap(500, 500, (30, 176, 162))
    out2 = MPL.compose_quad_cover_mosaic([blurry, sharp], size=360, gap=4, radius=16)
    assert not out2.isNull() and out2.size() == QSize(360, 360)
    assert _sample_rgb(out2, 90, 90)[:3] == (30, 176, 162)
    assert _sample_rgb(out2, 270, 270)[:3] == (30, 176, 162)

    # Given 3 pixmaps (with one null mixed in), still renders sharpest full-bleed
    out3 = MPL.compose_quad_cover_mosaic([QPixmap(), blurry, sharp], size=240, gap=4, radius=10)
    assert not out3.isNull() and out3.size() == QSize(240, 240)
    assert _sample_rgb(out3, 120, 120)[:3] == (30, 176, 162)


def test_compose_quad_cover_mosaic_empty_and_null_inputs_safe(app: QApplication) -> None:
    empty_out = MPL.compose_quad_cover_mosaic([], size=360, gap=4, radius=16)
    assert not empty_out.isNull()
    assert empty_out.size() == QSize(360, 360)
    assert _sample_rgb(empty_out, 0, 0)[3] == 0
    assert _sample_rgb(empty_out, 180, 180)[3] == 255

    nulls_out = MPL.compose_quad_cover_mosaic([QPixmap(), QPixmap()], size=200, gap=4, radius=0)
    assert not nulls_out.isNull()
    assert nulls_out.size() == QSize(200, 200)
    assert _sample_rgb(nulls_out, 0, 0)[3] == 255


# ============================================================================
# 5. Editorial Vector Chart Cover Generator (Dark & Light, CJK Unclipped)
# ============================================================================


def test_generate_editorial_chart_cover_dark_and_light_modes(app: QApplication) -> None:
    dark_cov = MPL.generate_editorial_chart_cover(
        "港台地区榜",
        subtitle="QQ音乐官方港台热播单曲风向标",
        badge="港台官方榜",
        palette_seed="qq-hk-tw-top",
        dark=True,
        size=360,
    )
    light_cov = MPL.generate_editorial_chart_cover(
        "港台地区榜",
        subtitle="QQ音乐官方港台热播单曲风向标",
        badge="港台官方榜",
        palette_seed="qq-hk-tw-top",
        dark=False,
        size=360,
    )
    assert not dark_cov.isNull() and dark_cov.size() == QSize(360, 360)
    assert not light_cov.isNull() and light_cov.size() == QSize(360, 360)

    lum_dark = _mean_luminance(dark_cov)
    lum_light = _mean_luminance(light_cov)
    assert lum_dark < 0.35, f"Expected dark cover luminance < 0.35, got {lum_dark:.3f}"
    assert lum_light > 0.65, f"Expected light cover luminance > 0.65, got {lum_light:.3f}"
    assert _pixmap_bytes_hash(dark_cov) != _pixmap_bytes_hash(light_cov)


def test_generate_editorial_chart_cover_distinct_per_palette_seed_and_deterministic(app: QApplication) -> None:
    seeds = ("qq-hot-top", "qq-hk-tw-top", "qq-new-releases", "wy-soaring-top", "qq-acg-anime")
    digests = []
    for seed in seeds:
        cov = MPL.generate_editorial_chart_cover(
            "官方榜单",
            subtitle="实时热歌精选",
            badge="官方榜",
            palette_seed=seed,
            dark=True,
            size=360,
        )
        assert not cov.isNull() and cov.size() == QSize(360, 360)
        digests.append(_pixmap_bytes_hash(cov))

    assert len(set(digests)) == len(seeds), "Every distinct palette_seed must render a distinct cover"

    # Same seed must be 100% deterministic
    repeat = MPL.generate_editorial_chart_cover(
        "官方榜单",
        subtitle="实时热歌精选",
        badge="官方榜",
        palette_seed="qq-hk-tw-top",
        dark=True,
        size=360,
    )
    assert _pixmap_bytes_hash(repeat) == digests[1]


def test_generate_editorial_chart_cover_long_cjk_title_unclipped_and_empty_safe(app: QApplication) -> None:
    long_cov = MPL.generate_editorial_chart_cover(
        "高分影视原声 OST · 华语与欧美电影配乐经典合集精选排行榜",
        subtitle="久石让 / 坂本龙一 / 汉斯·季默 / 华语高分电影原声与交响现场无损珍藏",
        badge="影视原声官方榜",
        palette_seed="qq-film-ost",
        dark=True,
        size=360,
    )
    assert not long_cov.isNull() and long_cov.size() == QSize(360, 360)

    # Verify outer horizontal text-bleed margin (left/right 4px columns in typography zone) stays free of white ink
    img = long_cov.toImage()
    bright_edge_pixels = 0
    for y in range(140, 340):
        for x in (2, 3, 356, 357):
            c = img.pixelColor(x, y)
            if c.red() > 210 and c.green() > 210 and c.blue() > 210:
                bright_edge_pixels += 1
    assert bright_edge_pixels == 0, f"Detected clipped CJK ink at outer cover margin: {bright_edge_pixels} px"

    # Empty strings and custom sizes must render cleanly
    blank_cov = MPL.generate_editorial_chart_cover("", "", "", palette_seed="", dark=False, size=180)
    assert not blank_cov.isNull() and blank_cov.size() == QSize(180, 180)


# ============================================================================
# 6. Album Cover URL Deduplication for 4-Tile Mosaics
# ============================================================================


def test_deduplicate_cover_urls_collapses_cross_size_and_cross_mirror_same_albums() -> None:
    urls = [
        # Same QQ album across http/https, y.qq.com/y.gtimg.cn, R300/R500/R800 -> collapses to 1
        "http://y.gtimg.cn/music/photo_new/T002R300x300M0000039MnYb0qxYhV.jpg",
        "https://y.gtimg.cn/music/photo_new/T002R500x500M0000039MnYb0qxYhV.jpg",
        "https://y.qq.com/music/photo_new/T002R800x800M0000039MnYb0qxYhV.jpg",
        # Stale QQ T003 chart banner + private IP + empty -> filtered out
        "https://y.gtimg.cn/music/photo_new/T003R300x300M000002tLtYc18Oqpk.jpg",
        "http://127.0.0.1/internal.jpg",
        "",
        # Same NetEase album across p1/p2 mirrors and different ?param -> collapses to 1
        "http://p1.music.126.net/albumA==/109951169876543210.jpg?param=130y130",
        "https://p2.music.126.net/albumA==/109951169876543210.jpg?param=500y500",
        # Same iTunes album across is1/is2 mirrors and 100x100 vs 600x600 -> collapses to 1
        "https://is1-ssl.mzstatic.com/image/thumb/Music/v4/11/22/33/100x100bb.jpg",
        "https://is2-ssl.mzstatic.com/image/thumb/Music/v4/11/22/33/600x600bb.jpg",
        # Distinct 4th & 5th albums (5th truncated by limit=4)
        "https://y.gtimg.cn/music/photo_new/T002R300x300M000002eFUFm2XYZ7z.jpg",
        "https://y.gtimg.cn/music/photo_new/T002R300x300M000004AbCdEf12345.jpg",
    ]
    deduped = MPL.deduplicate_cover_urls(urls, limit=4)
    assert len(deduped) == 4
    assert deduped[0] == "https://y.gtimg.cn/music/photo_new/T002R500x500M0000039MnYb0qxYhV.jpg"
    assert deduped[1] == "https://p1.music.126.net/albumA==/109951169876543210.jpg?param=500y500"
    assert deduped[2] == "https://is1-ssl.mzstatic.com/image/thumb/Music/v4/11/22/33/600x600bb.jpg"
    assert deduped[3] == "https://y.gtimg.cn/music/photo_new/T002R500x500M000002eFUFm2XYZ7z.jpg"


def test_deduplicate_cover_urls_edge_limits_and_backward_compat() -> None:
    urls = [
        "https://y.gtimg.cn/music/photo_new/T002R300x300M000001AAAAAA11111.jpg",
        "https://y.gtimg.cn/music/photo_new/T002R300x300M000002BBBBBB22222.jpg",
        "https://y.gtimg.cn/music/photo_new/T002R300x300M000003CCCCCC33333.jpg",
    ]
    assert MPL.deduplicate_cover_urls(urls, limit=2) == [
        "https://y.gtimg.cn/music/photo_new/T002R500x500M000001AAAAAA11111.jpg",
        "https://y.gtimg.cn/music/photo_new/T002R500x500M000002BBBBBB22222.jpg",
    ]
    assert MPL.deduplicate_cover_urls(urls, limit=0) == []
    assert MPL.deduplicate_cover_urls([], limit=4) == []

    # Existing exports remain intact
    assert "upgrade_cover_url" in MA.__all__
    assert "upgrade_artwork_url_hd" in MA.__all__
    assert "is_stale_duplicate_chart_cover" in MA.__all__
    assert "extract_dominant_ambient_rgb" in MA.__all__
    assert "PlaylistLoader" in MPL.__all__
    assert "BatchDownloadResolver" in MPL.__all__
    assert "compose_quad_cover_mosaic" in MPL.__all__
    assert "generate_editorial_chart_cover" in MPL.__all__
    assert "deduplicate_cover_urls" in MPL.__all__


def test_end_to_end_editorial_tiles_into_mosaic_and_ambient_rgb(app: QApplication) -> None:
    """Chaining editorial chart covers -> 2x2 mosaic -> ambient RGB works seamlessly end-to-end."""
    tiles = [
        MPL.generate_editorial_chart_cover("热歌榜", "华语热播", "官方榜", palette_seed="seed-a", dark=True, size=240),
        MPL.generate_editorial_chart_cover("新歌榜", "每日速递", "官方榜", palette_seed="seed-b", dark=True, size=240),
        MPL.generate_editorial_chart_cover("飙升榜", "24h飙升", "官方榜", palette_seed="seed-c", dark=True, size=240),
        MPL.generate_editorial_chart_cover("港台地区榜", "港台风向标", "官方榜", palette_seed="seed-d", dark=True, size=240),
    ]
    mosaic = MPL.compose_quad_cover_mosaic(tiles, size=360, gap=4, radius=16)
    assert not mosaic.isNull() and mosaic.size() == QSize(360, 360)

    rgb = MA.extract_dominant_ambient_rgb(mosaic)
    assert isinstance(rgb, tuple) and len(rgb) == 3
    assert all(isinstance(ch, int) and 0 <= ch <= 255 for ch in rgb)

