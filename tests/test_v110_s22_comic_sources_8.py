"""COZONE v1.1.0 S22 offline verification suite: 2 -> 9 online comic sources, OPDS-PSE 1.2/2.0,
SSRF & pixel-bomb defenses, shimmer source switching without cross-contamination, [page-1..page+4]
viewport async pre-decoding, chapter-ID page restoration, and 4-theme WCAG >= 4.5:1 contrast.

100% offline: socket egress blocked via autouse fixture; synthetic desensitized fixtures only.
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import socket
import struct
import threading
import time
from typing import Any
import zlib

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import (
    QBuffer,
    QByteArray,
    QCoreApplication,
    QEvent,
    QIODevice,
    Qt,
)
from PySide6.QtGui import QColor, QFont, QImage, QLinearGradient, QPainter
from PySide6.QtWidgets import QApplication, QMenu

from cozone.core import comic_models as C
from cozone.core import comic_open_sources as OS
from cozone.core import settings
from cozone.core.comic_models import (
    Chapter,
    ChapterPage,
    ComicDetail,
    ComicError,
    ComicItem,
    ComicPage,
    PageRef,
)
from cozone.core.comic_store import ComicStore
from cozone.gui.studio import comic_reader as cr_mod
from cozone.gui.studio import comic_section as cs_mod
from cozone.gui.studio.comic_reader import ComicReader
from cozone.gui.studio.comic_section import ComicSection
from cozone.gui.studio.motion import set_force_motion_for_tests
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme
from tests.test_v088_ui_polish import FORBIDDEN_DISCLOSURE_RE

REPO_ROOT = Path(__file__).resolve().parent.parent
SCREENS_DIR = Path(r"D:\cozone-build\verify-110\screens")
GO = lambda: False  # noqa: E731

MD_ID_1 = "11111111-2222-3333-4444-555555555555"
MD_CH_1 = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"

S22_TOUCHED_FILES = (
    REPO_ROOT / "cozone/core/comic_models.py",
    REPO_ROOT / "cozone/core/comic_mangadex.py",
    REPO_ROOT / "cozone/core/comic_webtoon.py",
    REPO_ROOT / "cozone/core/comic_open_sources.py",
    REPO_ROOT / "cozone/gui/studio/comic_section.py",
    REPO_ROOT / "cozone/gui/studio/comic_reader.py",
)


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    inst = QApplication.instance() or QApplication([])
    studio_theme.apply("obsidian", app=inst)
    return inst


@pytest.fixture(autouse=True)
def _isolate_env_and_block_network(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    app_root = tmp_path / "app"
    for idx, var in enumerate(("APPDATA", "LOCALAPPDATA", "USERPROFILE", "HOME", "TEMP", "TMP")):
        d = tmp_path / f"sbox_{idx}"
        d.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv(var, str(d))
    app_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "app_dir", lambda: app_root)

    def _deny_socket(*args: Any, **kwargs: Any):
        raise AssertionError(f"Offline test attempted real network socket connection: {args!r}")

    monkeypatch.setattr(socket, "create_connection", _deny_socket)

    prev_theme = studio_theme.name
    prev_reduced = studio_theme.reduced_motion
    set_force_motion_for_tests(False)
    try:
        yield app_root
    finally:
        set_force_motion_for_tests(False)
        studio_theme.apply(prev_theme, reduced_motion=prev_reduced)


def _flush_qt(qapp: QApplication) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    qapp.processEvents()


def _wait_until(qapp: QApplication, pred, timeout_s: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        qapp.processEvents()
        if pred():
            return True
        time.sleep(0.008)
    qapp.processEvents()
    return bool(pred())


def _fast_png(w: int = 16, h: int = 24) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    raw = b"".join(b"\0" + b"\x7a" * w for _ in range(h))
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 0, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


def _poster_png(title: str, top_hex: str, bot_hex: str, badge: str = "") -> bytes:
    img = QImage(256, 364, QImage.Format_ARGB32)
    p = QPainter(img)
    p.setRenderHint(QPainter.Antialiasing, True)
    grad = QLinearGradient(0, 0, 256, 364)
    grad.setColorAt(0.0, QColor(top_hex))
    grad.setColorAt(1.0, QColor(bot_hex))
    p.fillRect(img.rect(), grad)
    p.setPen(QColor(255, 255, 255, 70))
    p.drawRoundedRect(10, 10, 236, 344, 12, 12)
    if badge:
        f_b = QFont()
        f_b.setPointSize(10)
        f_b.setBold(True)
        p.setFont(f_b)
        p.setPen(QColor(255, 255, 255, 225))
        p.drawText(20, 36, badge)
    f_t = QFont()
    f_t.setPointSize(15)
    f_t.setBold(True)
    p.setFont(f_t)
    p.setPen(QColor(255, 255, 255))
    p.drawText(img.rect().adjusted(18, 60, -18, -40), Qt.AlignCenter | Qt.TextWordWrap, title)
    p.end()
    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QIODevice.WriteOnly)
    img.save(buf, "PNG")
    buf.close()
    return bytes(ba)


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
    assert pm is not None, f"Property {prop!r} missing in {selector_substr!r}: {block!r}"
    return QColor(pm.group(1))


class _FakeClock:
    def __init__(self, t: float = 20_000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def sleep(self, sec: float) -> None:
        self.t += max(0.0, float(sec))


class _RouteFakeHttp:
    """Deterministic URL-routed offline HTTP responder recording all outbound requests."""

    def __init__(self, routes: dict[str, Any] | None = None) -> None:
        self.routes: dict[str, Any] = dict(routes or {})
        self.calls: list[str] = []

    def add(self, prefix_or_url: str, response: Any) -> None:
        self.routes[prefix_or_url] = response

    def __call__(
        self,
        method: str,
        url: str,
        *,
        max_bytes: int,
        cancel=None,
        body: bytes | None = None,
        timeout: float = 25.0,
        referer: str = "",
    ) -> tuple[int, dict[str, str], bytes]:
        _ = (method, max_bytes, cancel, body, timeout, referer)
        self.calls.append(url)
        matched = None
        if url in self.routes:
            matched = self.routes[url]
        else:
            for key, val in self.routes.items():
                if url.startswith(key) or key in url:
                    matched = val
                    break
        if matched is None:
            raise AssertionError(f"Unrouted offline HTTP request: {url}")
        if callable(matched):
            matched = matched(url)
        if isinstance(matched, Exception):
            raise matched
        status, headers, payload = matched
        if isinstance(payload, (dict, list)):
            import json

            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            hdrs = {"content-type": "application/json", **headers}
        elif isinstance(payload, str):
            raw = payload.encode("utf-8")
            hdrs = dict(headers)
        else:
            raw = bytes(payload)
            hdrs = dict(headers)
        return status, hdrs, raw


# =========================================================================== 1. Registry, UTF-8 LF & Disclosure Hygiene


def test_online_source_registry_has_9_sources_zero_io_on_init_and_clean_hygiene() -> None:
    specs = OS.online_source_specs()
    keys = [sp.key for sp in specs]
    assert len(specs) == 9
    assert keys == [
        "webtoon",
        "mangadex",
        "mangadex_zh",
        "archive_manga",
        "archive_comics",
        "peppercarrot",
        "xkcd",
        "wikimedia_comics",
        "opds_pse",
    ]
    for sp in specs:
        assert sp.title and sp.credit and len(sp.categories) >= 3

    built = OS.build_open_comic_sources()
    assert set(built.keys()) == {
        "mangadex_zh",
        "archive_manga",
        "archive_comics",
        "peppercarrot",
        "xkcd",
        "wikimedia_comics",
        "opds_pse",
    }
    for key, src in built.items():
        assert src.key == key
        assert src.online is True
        assert callable(src.search)
        assert callable(src.detail)
        assert callable(src.chapters)
        assert callable(src.pages)
        assert callable(src.read)
        assert callable(src.cover)
        src.close()

    # Pure UTF-8 LF (0 CRLF, 0 BOM) and 0 FORBIDDEN_DISCLOSURE_RE hits across all touched files + this test
    for path in (*S22_TOUCHED_FILES, Path(__file__).resolve()):
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM found in {path.name}"
        assert b"\r\n" not in raw, f"CRLF line endings found in {path.name}"
        txt = raw.decode("utf-8")
        assert FORBIDDEN_DISCLOSURE_RE.findall(txt) == [], f"Disclosure hit in {path.name}"


# =========================================================================== 2. Offline Fake-HTTP E2E for All 7 New Sources


def test_mangadex_zh_strict_chinese_filter_and_manhua_manhwa_columns() -> None:
    clk = _FakeClock()
    png_data = _fast_png(20, 30)
    manga_row = {
        "id": MD_ID_1,
        "type": "manga",
        "attributes": {
            "title": {"en": "Frieren"},
            "altTitles": [{"zh-hans": "葬送的芙莉莲"}],
            "description": {"zh": "精灵魔法使的旅途"},
            "contentRating": "safe",
            "year": 2020,
            "tags": [],
        },
        "relationships": [{"type": "cover_art", "attributes": {"fileName": "cov.jpg"}}],
    }
    ch_row = {
        "id": MD_CH_1,
        "attributes": {"chapter": "1", "title": "启程", "translatedLanguage": "zh", "pages": 2, "externalUrl": None},
        "relationships": [{"type": "scanlation_group", "attributes": {"name": "星辰汉化"}}],
    }
    net = _RouteFakeHttp(
        {
            "https://api.mangadex.org/chapter?": (
                200,
                {},
                {"result": "ok", "total": 1, "data": [{"id": MD_CH_1, "relationships": [{"type": "manga", "id": MD_ID_1}]}]},
            ),
            f"https://api.mangadex.org/manga/{MD_ID_1}/feed": (200, {}, {"result": "ok", "total": 1, "data": [ch_row]}),
            f"https://api.mangadex.org/manga/{MD_ID_1}?": (200, {}, {"result": "ok", "data": manga_row}),
            "https://api.mangadex.org/manga?": (200, {}, {"result": "ok", "total": 1, "data": [manga_row]}),
            f"https://api.mangadex.org/at-home/server/{MD_CH_1}": (
                200,
                {},
                {"result": "ok", "baseUrl": "https://uploads.mangadex.org", "chapter": {"hash": "ab" * 16, "data": ["01.png", "02.png"]}},
            ),
            "https://uploads.mangadex.org/": (200, {"content-type": "image/png"}, png_data),
        }
    )
    src = OS.MangaDexZhSource(http=net, clock=clk, wall=clk, sleep=clk.sleep, max_retries=0)
    try:
        # Browse popular -> strictly zh & zh-hk, zero English leak
        src.category = "popular"
        cat_page = src.search("", 1, GO)
        assert len(cat_page.items) == 1
        assert cat_page.items[0].source == "mangadex_zh"
        assert cat_page.items[0].title == "葬送的芙莉莲"
        assert "availableTranslatedLanguage%5B%5D=zh" in net.calls[-1]
        assert "availableTranslatedLanguage%5B%5D=zh-hk" in net.calls[-1]
        assert "availableTranslatedLanguage%5B%5D=en" not in net.calls[-1]

        # Browse zh_manhua & kr_manhwa originalLanguage filters
        src.browse("zh_manhua", 1, GO)
        assert "originalLanguage%5B%5D=zh" in net.calls[-1]
        src.browse("kr_manhwa", 1, GO)
        assert "originalLanguage%5B%5D=ko" in net.calls[-1]

        # Keyword search + detail + chapters + pages + read
        s_res = src.search("芙莉莲", 1, GO)
        assert len(s_res.items) == 1
        assert "availableTranslatedLanguage%5B%5D=en" not in net.calls[-1]
        det = src.detail(MD_ID_1, GO)
        assert det.item.source == "mangadex_zh" and "精灵" in det.description
        chs = src.chapters(MD_ID_1, 1, GO)
        assert len(chs.chapters) == 1 and chs.chapters[0].language == "zh"
        refs = src.pages(MD_CH_1, GO)
        assert len(refs) == 2
        assert src.read(refs[0], GO) == png_data
    finally:
        src.close()


def test_archive_manga_and_archive_comics_iiif_bookreader_and_multivolume() -> None:
    clk = _FakeClock()
    png_data = _fast_png(24, 36)
    iiif_v2 = {
        "sequences": [
            {
                "canvases": [
                    {
                        "images": [
                            {
                                "resource": {
                                    "@id": "https://iiif.archive.org/image/iiif/2/manga_01%2Fp0.jpg/full/full/0/default.jpg",
                                    "service": {"@id": "https://iiif.archive.org/image/iiif/2/manga_01%2Fp0.jpg"},
                                }
                            }
                        ]
                    },
                    {
                        "images": [
                            {
                                "resource": {
                                    "@id": "https://iiif.archive.org/image/iiif/2/manga_01%2Fp1.jpg/full/full/0/default.jpg"
                                }
                            }
                        ]
                    },
                ]
            }
        ]
    }
    iiif_v3 = {
        "items": [
            {"items": [{"items": [{"body": {"id": "https://iiif.archive.org/iiif/3/comic_01/0/full/max/0/default.jpg"}}]}]},
            {"items": [{"items": [{"body": {"id": "https://iiif.archive.org/iiif/3/comic_01/1/full/max/0/default.jpg"}}]}]},
        ]
    }
    net = _RouteFakeHttp(
        {
            "https://archive.org/advancedsearch.php?": lambda u: (
                200,
                {},
                {
                    "response": {
                        "numFound": 2,
                        "docs": [
                            {"identifier": "manga_01", "title": "银河铁道物语", "creator": "松本", "year": "1981", "imagecount": 2},
                            {"identifier": "manga_vols", "title": "多卷轻小说画集", "creator": "插画师", "year": "2022"},
                        ]
                        if "collection%3A%28manga%29" in u
                        else [
                            {"identifier": "comic_01", "title": "Golden Age Tales", "creator": "Indie Press", "year": "1952"}
                        ],
                    }
                },
            ),
            "https://archive.org/metadata/manga_01": (
                200,
                {},
                {
                    "metadata": {
                        "title": "银河铁道物语",
                        "creator": ["松本"],
                        "description": "<p>宇宙蒸汽列车奇幻旅程</p>",
                        "subject": "manga; scifi; adventure",
                        "imagecount": "2",
                    },
                    "files": [{"name": "manga_01_jp2.zip", "source": "derivative"}],
                },
            ),
            "https://archive.org/metadata/manga_vols": (
                200,
                {},
                {
                    "metadata": {"title": "多卷轻小说画集", "imagecount": "3"},
                    "files": [
                        {"name": "vol01_jp2.zip", "source": "derivative"},
                        {"name": "vol02_jp2.zip", "source": "derivative"},
                    ],
                },
            ),
            "https://archive.org/metadata/comic_01": (
                200,
                {},
                {
                    "metadata": {"title": "Golden Age Tales", "creator": "Indie Press", "subject": ["comics", "golden age"]},
                    "files": [],
                },
            ),
            "https://iiif.archive.org/iiif/manga_01/manifest.json": (200, {}, iiif_v2),
            "https://iiif.archive.org/iiif/manga_vols$vol01/manifest.json": (404, {}, {}),
            "https://iiif.archive.org/iiif/comic_01/manifest.json": (200, {}, iiif_v3),
            "https://iiif.archive.org/": (200, {"content-type": "image/jpeg"}, png_data),
            "https://archive.org/download/manga_vols/vol01.zip/page/": (200, {"content-type": "image/jpeg"}, png_data),
            "https://archive.org/services/img/": (200, {"content-type": "image/jpeg"}, png_data),
        }
    )

    manga_src = OS.ArchiveMangaSource(http=net, clock=clk, wall=clk, sleep=clk.sleep)
    comic_src = OS.ArchiveComicsSource(http=net, clock=clk, wall=clk, sleep=clk.sleep)
    try:
        assert manga_src.right_to_left is True
        assert comic_src.right_to_left is False

        # 1. ArchiveMangaSource catalog, detail, IIIF v2 streaming & multi-volume BookReader fallback
        mpage = manga_src.search("银河", 1, GO)
        assert len(mpage.items) == 2 and mpage.items[0].source == "archive_manga"
        det = manga_src.detail("manga_01", GO)
        assert det.authors == ("松本",) and "scifi" in det.tags and "<p>" not in det.description
        chs = manga_src.chapters("manga_01", 1, GO)
        assert len(chs.chapters) == 1
        refs = manga_src.pages(chs.chapters[0].id, GO)
        assert len(refs) == 2
        assert manga_src.read(refs[0], GO) == png_data
        assert manga_src.cover(mpage.items[0].cover, GO) == png_data

        vol_chs = manga_src.chapters("manga_vols", 1, GO)
        assert [c.id for c in vol_chs.chapters] == ["manga_vols::vol::vol01", "manga_vols::vol::vol02"]
        vol_refs = manga_src.pages("manga_vols::vol::vol01", GO)
        assert len(vol_refs) == 3
        assert manga_src.read(vol_refs[1], GO) == png_data

        # 2. ArchiveComicsSource Golden Age category + IIIF v3 manifest streaming
        comic_src.category = "golden_age"
        cpage = comic_src.search("", 1, GO)
        assert len(cpage.items) == 1 and cpage.items[0].source == "archive_comics"
        c_refs = comic_src.pages("comic_01", GO)
        assert len(c_refs) == 2
        assert comic_src.read(c_refs[0], GO) == png_data
    finally:
        manga_src.close()
        comic_src.close()


def test_peppercarrot_multilingual_episodes_and_xkcd_volumes() -> None:
    clk = _FakeClock()
    png_data = _fast_png(30, 42)
    net = _RouteFakeHttp(
        {
            "https://www.peppercarrot.com/0_sources/episodes.json": (
                200,
                {},
                [
                    {"name": "ep01_Potion-of-Flight", "total_pages": 3, "translated_languages": ["cn", "en", "ja"]},
                    {"name": "ep02_Rainbow-potions", "total_pages": 4, "translated_languages": ["cn", "en"]},
                ],
            ),
            "https://www.peppercarrot.com/0_sources/": (200, {"content-type": "image/jpeg"}, png_data),
            "https://xkcd.com/info.0.json": (
                200,
                {},
                {
                    "num": 406,
                    "year": "2026",
                    "month": "12",
                    "day": "13",
                    "safe_title": "Venting",
                    "alt": "Geek punchline text",
                    "img": "https://imgs.xkcd.com/comics/venting.png",
                },
            ),
            "https://xkcd.com/353/info.0.json": (
                200,
                {},
                {
                    "num": 353,
                    "year": "2007",
                    "month": "12",
                    "day": "5",
                    "safe_title": "Python",
                    "alt": "import antigravity",
                    "img": "https://imgs.xkcd.com/comics/python.png",
                },
            ),
            "https://xkcd.com/405/info.0.json": (
                200,
                {},
                {
                    "num": 405,
                    "year": "2008",
                    "safe_title": "Journal 3",
                    "alt": "Hat guy",
                    "img": "https://imgs.xkcd.com/comics/journal_3.png",
                },
            ),
            "https://imgs.xkcd.com/comics/": (200, {"content-type": "image/png"}, png_data),
        }
    )

    pc = OS.PepperCarrotSource(http=net, clock=clk, wall=clk, sleep=clk.sleep)
    xk = OS.XkcdSource(http=net, clock=clk, wall=clk, sleep=clk.sleep)
    try:
        # Pepper&Carrot cn default -> anthology + 2 localized episodes
        pc_res = pc.search("", 1, GO)
        assert len(pc_res.items) == 3
        assert pc_res.items[0].id == "anthology:cn"
        assert "彩虹魔药" in pc_res.items[1].title
        assert "飞行药水" in pc_res.items[2].title
        anth_chs = pc.chapters("anthology:cn", 1, GO)
        assert len(anth_chs.chapters) == 2
        single_chs = pc.chapters("cn/ep02_Rainbow-potions", 1, GO)
        assert len(single_chs.chapters) == 1 and single_chs.chapters[0].id == "cn/ep02_Rainbow-potions"
        pc_refs = pc.pages("cn/ep01_Potion-of-Flight", GO)
        assert len(pc_refs) == 3
        assert pc.read(pc_refs[0], GO) == png_data

        # Switch Pepper&Carrot language to Japanese
        pc.category = "ja"
        ja_res = pc.search("Flight", 1, GO)
        assert len(ja_res.items) == 1 and ja_res.items[0].id == "ja/ep01_Potion-of-Flight"

        # xkcd volume grouping skips #404 easter egg + direct #353 search + strip chapter lazy read
        xk_vols = xk.search("", 1, GO)
        assert len(xk_vols.items) >= 1
        top_vol = xk_vols.items[0]
        assert top_vol.id == "vol:401-406"
        v_chs = xk.chapters(top_vol.id, 1, GO)
        # volstrip + issues 401, 402, 403, 405, 406 (#404 excluded!)
        ch_ids = [c.id for c in v_chs.chapters]
        assert "volstrip:401-406" in ch_ids
        assert "issue:404" not in ch_ids
        assert "issue:405" in ch_ids

        with pytest.raises(ComicError) as e404:
            xk.pages("issue:404", GO)
        assert e404.value.kind == "missing"

        num_hit = xk.search("#353", 1, GO)
        assert len(num_hit.items) == 1 and num_hit.items[0].id == "issue:353"
        det_353 = xk.detail("issue:353", GO)
        assert "import antigravity" in det_353.description
        refs_strip = xk.pages("volstrip:401-406", GO)
        assert len(refs_strip) == 5  # 401, 402, 403, 405, 406
        assert xk.read(refs_strip[3], GO) == png_data  # index 3 -> issue 405
    finally:
        pc.close()
        xk.close()


def test_wikimedia_commons_and_opds_pse_12_and_20_streaming() -> None:
    clk = _FakeClock()
    png_data = _fast_png(28, 38)

    opds_root_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom" xmlns:pse="http://vaemendis.net/opds-pse/ns">
      <title>Demo Komga OPDS</title>
      <link rel="search" type="application/opensearchdescription+xml" href="/opds/v1.2/search.xml"/>
      <link rel="next" type="application/atom+xml" href="/opds/v1.2/catalog?page=2"/>
      <entry>
        <id>book-direct-1</id>
        <title>星海巡航 第 1 卷</title>
        <author><name>林海</name></author>
        <summary>单卷直读 PSE 漫画</summary>
        <category term="scifi" label="科幻"/>
        <link rel="http://opds-spec.org/image/thumbnail" type="image/jpeg" href="/api/v1/books/b1/thumbnail"/>
        <link rel="http://vaemendis.net/opds-pse/stream" type="image/jpeg"
              href="/api/v1/books/b1/pages/{pageNumber}?zero_based=true&amp;max_width={maxWidth}" pse:count="4"/>
      </entry>
      <entry>
        <id>series-1</id>
        <title>深空纪元系列</title>
        <author><name>远航者</name></author>
        <summary>多章节连载漫画系列</summary>
        <link rel="subsection" type="application/atom+xml;profile=opds-catalog;kind=acquisition" href="/opds/v1.2/series/s1"/>
      </entry>
    </feed>"""

    opds_search_desc = """<?xml version="1.0" encoding="UTF-8"?>
    <OpenSearchDescription xmlns="http://a9.com/-/spec/opensearch/1.1/">
      <Url type="application/atom+xml" template="https://komga.example.org/opds/v1.2/catalog?search={searchTerms}"/>
    </OpenSearchDescription>"""

    opds_series_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom" xmlns:pse="http://vaemendis.net/opds-pse/ns">
      <entry>
        <id>s1-ch1</id>
        <title>深空纪元 第 1 话</title>
        <link rel="http://vaemendis.net/opds-pse/stream" type="image/jpeg"
              href="/api/v1/books/s1c1/pages/{pageNumber}?zero_based=false" pse:count="3"/>
      </entry>
      <entry>
        <id>s1-ch2</id>
        <title>深空纪元 第 2 话</title>
        <link rel="http://vaemendis.net/opds-pse/stream" type="image/jpeg"
              href="/api/v1/books/s1c2/pages/{pageNumber}?zero_based=true" pse:count="5"/>
      </entry>
    </feed>"""

    opds2_json = {
        "metadata": {"title": "Kavita OPDS 2.0"},
        "publications": [
            {
                "metadata": {"identifier": "opds2-b1", "title": {"zh": "OPDS2 云端画册"}, "numberOfPages": 3},
                "images": [{"href": "https://kavita.example.org/covers/b1.jpg"}],
                "links": [{"rel": "http://vaemendis.net/opds-pse/stream", "href": "https://kavita.example.org/p/{pageNumber}"}],
            }
        ],
    }

    net = _RouteFakeHttp(
        {
            "https://commons.wikimedia.org/w/api.php?": lambda u: (
                200,
                {},
                {
                    "query": {
                        "pages": {
                            "10": {
                                "ns": 6,
                                "title": "File:Hokusai_Manga_01.jpg",
                                "imageinfo": [
                                    {
                                        "mime": "image/jpeg",
                                        "thumburl": "https://upload.wikimedia.org/wikipedia/commons/thumb/a/a1/Hokusai_01.jpg",
                                        "url": "https://upload.wikimedia.org/wikipedia/commons/a/a1/Hokusai_01.jpg",
                                    }
                                ],
                            },
                            "11": {
                                "ns": 6,
                                "title": "File:Hokusai_Manga_02.jpg",
                                "imageinfo": [
                                    {
                                        "mime": "image/jpeg",
                                        "thumburl": "https://upload.wikimedia.org/wikipedia/commons/thumb/a/a2/Hokusai_02.jpg",
                                    }
                                ],
                            },
                        }
                    }
                }
                if "gcmtitle=Category%3ALittle_Nemo" in u
                else {
                    "query": {
                        "pages": {
                            "1": {"ns": 14, "title": "Category:Little_Nemo", "categoryinfo": {"files": 2}},
                            "2": {
                                "ns": 6,
                                "title": "File:Single_Comic_Plate.png",
                                "imageinfo": [
                                    {
                                        "mime": "image/png",
                                        "thumburl": "https://upload.wikimedia.org/wikipedia/commons/thumb/1/11/Plate.png",
                                    }
                                ],
                            },
                        }
                    }
                },
            ),
            "https://upload.wikimedia.org/": (200, {"content-type": "image/jpeg"}, png_data),
            "https://komga.example.org/opds/v1.2/search.xml": (200, {"content-type": "application/xml"}, opds_search_desc),
            "https://komga.example.org/opds/v1.2/catalog?search=": (200, {"content-type": "application/atom+xml"}, opds_root_xml),
            "https://komga.example.org/opds/v1.2/series/s1": (200, {"content-type": "application/atom+xml"}, opds_series_xml),
            "https://komga.example.org/opds/v1.2/catalog": (200, {"content-type": "application/atom+xml"}, opds_root_xml),
            "https://komga.example.org/api/v1/books/": (200, {"content-type": "image/jpeg"}, png_data),
            "https://kavita.example.org/opds2.json": (200, {"content-type": "application/opds+json"}, opds2_json),
            "https://kavita.example.org/": (200, {"content-type": "image/jpeg"}, png_data),
        }
    )

    wm = OS.WikimediaComicsSource(http=net, clock=clk, wall=clk, sleep=clk.sleep)
    opds = OS.OpdsPseComicSource(
        http=net,
        clock=clk,
        wall=clk,
        sleep=clk.sleep,
        feed_url="https://komga.example.org/opds/v1.2/catalog",
    )
    try:
        # 1. Wikimedia Commons album & single plate
        w_cat = wm.search("", 1, GO)
        assert len(w_cat.items) == 2
        assert w_cat.items[0].id == "cat:Category:Little_Nemo"
        w_chs = wm.chapters("cat:Category:Little_Nemo", 1, GO)
        assert len(w_chs.chapters) == 1 and w_chs.chapters[0].pages == 2
        w_refs = wm.pages("cat:Category:Little_Nemo", GO)
        assert len(w_refs) == 2
        assert wm.read(w_refs[0], GO) == png_data

        # 2. OPDS 1.2 + PSE 1.1: direct book (0-based + maxWidth) & series sub-feed (1-based zero_based=false)
        o_page = opds.search("", 1, GO)
        assert len(o_page.items) == 2 and o_page.has_next is True
        direct_item, series_item = o_page.items[0], o_page.items[1]
        assert direct_item.title == "星海巡航 第 1 卷"

        det = opds.detail(direct_item.id, GO)
        assert det.authors == ("林海",) and "科幻" in det.tags
        d_chs = opds.chapters(direct_item.id, 1, GO)
        assert len(d_chs.chapters) == 1 and d_chs.chapters[0].pages == 4
        d_refs = opds.pages(d_chs.chapters[0].id, GO)
        assert len(d_refs) == 4
        assert opds.read(d_refs[2], GO) == png_data
        assert any("/api/v1/books/b1/pages/2?zero_based=true&max_width=1600" in u for u in net.calls)

        # Series sub-feed chapters with zero_based=false -> page index 0 requests page 1!
        s_chs = opds.chapters(series_item.id, 1, GO)
        assert len(s_chs.chapters) == 2
        s_refs = opds.pages(s_chs.chapters[0].id, GO)
        assert len(s_refs) == 3
        assert opds.read(s_refs[0], GO) == png_data
        assert any("/api/v1/books/s1c1/pages/1?zero_based=false" in u for u in net.calls)

        # OpenSearch Description XML discovery
        s_hits = opds.search("星海", 1, GO)
        assert len(s_hits.items) == 2
        assert any("search.xml" in u for u in net.calls)

        # 3. OPDS 2.0 JSON feed support
        opds.set_feed_url("https://kavita.example.org/opds2.json")
        j_page = opds.search("", 1, GO)
        assert len(j_page.items) == 1 and j_page.items[0].title == "OPDS2 云端画册"
        j_chs = opds.chapters(j_page.items[0].id, 1, GO)
        j_refs = opds.pages(j_chs.chapters[0].id, GO)
        assert len(j_refs) == 3 and opds.read(j_refs[1], GO) == png_data
    finally:
        wm.close()
        opds.close()


# =========================================================================== 3. SSRF, XXE & Pixel-Bomb Defenses


@pytest.mark.parametrize(
    "unsafe_url",
    [
        "http://127.0.0.1:8080/opds",
        "https://localhost/opds/v1.2/catalog",
        "http://10.0.0.12/opds",
        "http://172.16.10.2/opds",
        "http://192.168.1.50:9090/opds",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]:8080/opds",
        "http://[::ffff:127.0.0.1]/opds",
        "https://nas.local/opds",
        "https://komga.internal/opds",
        "file:///C:/Windows/win.ini",
        "ftp://public.example.org/comic.cbz",
        "https://admin:secret@komga.example.org/opds",
    ],
)
def test_ssrf_blocks_private_loopback_metadata_and_credential_urls_before_http(unsafe_url: str) -> None:
    net = _RouteFakeHttp()
    opds = OS.OpdsPseComicSource(http=net)
    try:
        with pytest.raises(ComicError) as exc:
            opds.set_feed_url(unsafe_url)
        assert exc.value.kind == "unsafe"
        assert net.calls == []
    finally:
        opds.close()


def test_ssrf_blocks_redirect_to_loopback_xxe_doctype_and_malformed_or_pixel_bomb_images() -> None:
    clk = _FakeClock()
    # 10000 x 6500 PNG header = 65,000,000 pixels (> MAX_PIXELS = 60,000,000)
    pixel_bomb_png = b"\x89PNG\r\n\x1a\n" + struct.pack(">I4sIIBBBBB", 13, b"IHDR", 10000, 6500, 8, 2, 0, 0, 0)
    zero_dim_png = b"\x89PNG\r\n\x1a\n" + struct.pack(">I4sIIBBBBB", 13, b"IHDR", 0, 0, 8, 2, 0, 0, 0)
    xxe_xml = b'<?xml version="1.0"?><!DOCTYPE feed [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><feed>&xxe;</feed>'
    pse_ssrf_xml = """<?xml version="1.0"?>
    <feed xmlns="http://www.w3.org/2005/Atom" xmlns:pse="http://vaemendis.net/opds-pse/ns">
      <entry>
        <id>bad-pse</id><title>Evil PSE</title>
        <link rel="http://vaemendis.net/opds-pse/stream" href="http://127.0.0.1:9000/p/{pageNumber}" pse:count="3"/>
      </entry>
    </feed>"""

    net = _RouteFakeHttp(
        {
            "https://safe.example.org/redirect-ssrf": (302, {"location": "http://169.254.169.254/latest/meta-data"}, b""),
            "https://safe.example.org/xxe.xml": (200, {"content-type": "application/atom+xml"}, xxe_xml),
            "https://safe.example.org/evil-pse.xml": (200, {"content-type": "application/atom+xml"}, pse_ssrf_xml),
            "https://safe.example.org/good.xml": (
                200,
                {"content-type": "application/atom+xml"},
                """<?xml version="1.0"?>
                <feed xmlns="http://www.w3.org/2005/Atom" xmlns:pse="http://vaemendis.net/opds-pse/ns">
                  <entry>
                    <id>b1</id><title>Image Test</title>
                    <link rel="http://vaemendis.net/opds-pse/stream" href="https://safe.example.org/img/{pageNumber}" pse:count="4"/>
                  </entry>
                </feed>""",
            ),
            "https://safe.example.org/img/0": (200, {"content-type": "image/png"}, pixel_bomb_png),
            "https://safe.example.org/img/1": (200, {"content-type": "text/html"}, b"<!DOCTYPE html><html>Error</html>"),
            "https://safe.example.org/img/2": (200, {"content-type": "image/png"}, zero_dim_png),
            "https://safe.example.org/img/3": (200, {"content-type": "application/octet-stream"}, b"MZ\x90\x00not_an_image"),
        }
    )

    opds = OS.OpdsPseComicSource(http=net, clock=clk, wall=clk, sleep=clk.sleep)
    try:
        # 1. Redirect hop to cloud metadata IP blocked before connecting to 169.254.169.254
        opds.set_feed_url("https://safe.example.org/redirect-ssrf")
        with pytest.raises(ComicError) as e_redir:
            opds.search("", 1, GO)
        assert e_redir.value.kind == "unsafe"
        assert not any("169.254.169.254" in c for c in net.calls)

        # 2. XXE DOCTYPE/ENTITY feed rejected
        opds.set_feed_url("https://safe.example.org/xxe.xml")
        with pytest.raises(ComicError) as e_xxe:
            opds.search("", 1, GO)
        assert e_xxe.value.kind == "unsafe"

        # 3. Embedded loopback PSE link inside public feed rejected
        opds.set_feed_url("https://safe.example.org/evil-pse.xml")
        with pytest.raises(ComicError) as e_pse:
            opds.search("", 1, GO)
        assert e_pse.value.kind == "unsafe"

        # 4. Malformed / HTML / Zero-dim / 65M-pixel bomb intercepted
        opds.set_feed_url("https://safe.example.org/good.xml")
        items = opds.search("", 1, GO).items
        ch_id = opds.chapters(items[0].id, 1, GO).chapters[0].id
        refs = opds.pages(ch_id, GO)

        with pytest.raises(ComicError) as e_bomb:
            opds.read(refs[0], GO)
        assert e_bomb.value.kind == "too_large"

        for idx in (1, 2, 3):
            with pytest.raises(ComicError) as e_bad:
                opds.read(refs[idx], GO)
            assert e_bad.value.kind == "unsupported"
    finally:
        opds.close()


# =========================================================================== 4. ComicSection 9-Source Switching & Shimmer


class _StubControlledSource:
    """Offline controllable ComicSource with optional gate to test source-switch race isolation."""

    def __init__(self, key: str, title: str, *, reading: str = "single", rtl: bool = False, feed_url: str = "") -> None:
        self.key = key
        self.title = title
        self.online = True
        self.reading = reading
        self.right_to_left = rtl
        self.category = ""
        self.languages = ("zh", "zh-hk")
        self.merge_languages = False
        self.ratings = ("safe", "suggestive")
        self.feed_url = feed_url
        self.gate: threading.Event | None = None
        self.calls: list[tuple] = []
        self._cover_png = _poster_png(title, "#1e3a8a", "#0f172a", key.upper())
        self._page_pngs = {
            i: _poster_png(f"{title}\nPage {i + 1}", "#1e293b", "#334155", f"P{i + 1}")
            for i in range(24)
        }

    def set_feed_url(self, url: str) -> str:
        checked = OS.validate_public_comic_url(url, allow_http=True) if url.strip() else ""
        self.feed_url = checked
        return checked

    def search(self, query: str, page: int, cancel) -> ComicPage:
        self.calls.append(("search", query, page))
        gate = self.gate
        if gate is not None:
            deadline = time.monotonic() + 3.0
            while not gate.is_set() and time.monotonic() < deadline:
                if callable(cancel) and cancel():
                    raise ComicError("已取消", "cancelled")
                time.sleep(0.008)
        items = [
            ComicItem(
                self.key,
                f"{self.key}-work-{i}",
                f"{self.title} 精选作品 {i}",
                f"https://cdn.example.org/{self.key}/{i}.png",
                f"第 {i} 卷 · 高清直读",
            )
            for i in range(1, 5)
        ]
        return ComicPage(items, page, False, len(items))

    def detail(self, comic_id: str, cancel) -> ComicDetail:
        _ = cancel
        return ComicDetail(
            ComicItem(self.key, comic_id, f"{self.title} · {comic_id}", f"https://cdn.example.org/{self.key}/1.png"),
            f"{self.title} 离线作品详情简介。",
            ("测试作者",),
            ("奇幻", "冒险"),
            f"https://example.org/{self.key}/{comic_id}",
        )

    def chapters(self, comic_id: str, page: int, cancel) -> ChapterPage:
        _ = cancel
        chs = [
            Chapter(f"{comic_id}::ch{n}", f"第 {n} 话 · 章节标题", str(n), "zh", self.title, 16)
            for n in range(1, 4)
        ]
        return ChapterPage(chs, page, False, len(chs))

    def pages(self, chapter_id: str, cancel) -> list[PageRef]:
        _ = cancel
        return [PageRef(chapter_id, i, f"{i:03d}.png") for i in range(16)]

    def read(self, page: PageRef, cancel) -> bytes:
        _ = cancel
        return self._page_pngs[page.index % len(self._page_pngs)]

    def cover(self, url: str, cancel) -> bytes:
        _ = (url, cancel)
        return self._cover_png

    def page_url(self, comic_id: str) -> str:
        return f"https://example.org/{self.key}/{comic_id}"

    def close(self) -> None:
        pass


def _build_9_stub_sources() -> tuple[_StubControlledSource, _StubControlledSource, dict[str, Any]]:
    wt = _StubControlledSource("webtoon", "WEBTOON 繁中", reading="strip", rtl=False)
    md = _StubControlledSource("mangadex", "MangaDex 全球", reading="single", rtl=True)
    extras: dict[str, Any] = {
        "mangadex_zh": _StubControlledSource("mangadex_zh", "MangaDex 中文", rtl=True),
        "archive_manga": _StubControlledSource("archive_manga", "Archive 日漫库", rtl=True),
        "archive_comics": _StubControlledSource("archive_comics", "Archive 欧美漫", rtl=False),
        "peppercarrot": _StubControlledSource("peppercarrot", "小辣椒与胡萝卜", reading="strip", rtl=False),
        "xkcd": _StubControlledSource("xkcd", "xkcd 极客条漫", rtl=False),
        "wikimedia_comics": _StubControlledSource("wikimedia_comics", "维基公版漫画", rtl=False),
        "opds_pse": OS.OpdsPseComicSource(
            http=_RouteFakeHttp(
                {
                    "https://opds.example.org/catalog": (
                        200,
                        {"content-type": "application/atom+xml"},
                        """<?xml version="1.0"?>
                        <feed xmlns="http://www.w3.org/2005/Atom" xmlns:pse="http://vaemendis.net/opds-pse/ns">
                          <entry>
                            <id>opds-1</id><title>OPDS 远端漫集 1</title>
                            <link rel="http://vaemendis.net/opds-pse/stream"
                                  href="https://opds.example.org/p/{pageNumber}" pse:count="12"/>
                          </entry>
                          <entry>
                            <id>opds-2</id><title>OPDS 远端漫集 2</title>
                            <link rel="http://vaemendis.net/opds-pse/stream"
                                  href="https://opds.example.org/p/{pageNumber}" pse:count="12"/>
                          </entry>
                        </feed>""",
                    ),
                    "https://opds.example.org/p/": (200, {"content-type": "image/png"}, _fast_png(60, 90)),
                }
            )
        ),
    }
    return wt, md, extras


def test_comic_section_9_sources_rapid_switch_no_cross_contamination_shimmer_and_opds_bar(
    qapp: QApplication, tmp_path: Path
) -> None:
    set_force_motion_for_tests(True)
    studio_theme.apply("obsidian", app=qapp, reduced_motion=False)
    wt, md, extras = _build_9_stub_sources()
    store = ComicStore(tmp_path / "s22_sec_db")
    section = ComicSection(store=store, online=md, webtoon=wt, extra_sources=extras)
    section.resize(1120, 720)
    section.show()
    qapp.processEvents()
    try:
        all_keys = section.online_source_keys()
        assert len(all_keys) == 9
        assert section.source_combo.count() == 9

        # Gate archive_manga & xkcd while rapidly switching across all 9 sources
        g_arch = threading.Event()
        g_xkcd = threading.Event()
        extras["archive_manga"].gate = g_arch
        extras["xkcd"].gate = g_xkcd

        section.on_enter()
        assert _wait_until(qapp, lambda: section._worker is None and section.grid.count() == 4)
        assert section.where.current == "webtoon"

        # Switch to gated archive_manga -> shimmer skeleton MUST appear immediately
        section.select_online_source("archive_manga")
        qapp.processEvents()
        assert section.active_online_source_key == "archive_manga"
        assert section.where.current == "hub"
        assert section.body.currentWidget() is section.browse_skeleton
        assert section.browse_skeleton.isVisible() is True
        assert section.browse_skeleton.is_animating() is True

        # Rapidly hop through xkcd (also gated) -> peppercarrot -> wikimedia_comics BEFORE releasing gates!
        section.select_online_source("xkcd")
        qapp.processEvents()
        assert section.body.currentWidget() is section.browse_skeleton
        section.select_online_source("peppercarrot")
        section.select_online_source("wikimedia_comics")

        # Release older gated sources out-of-order
        g_arch.set()
        g_xkcd.set()
        extras["archive_manga"].gate = None
        extras["xkcd"].gate = None

        assert _wait_until(qapp, lambda: section._worker is None and section.grid.count() == 4)
        assert section.active_online_source_key == "wikimedia_comics"
        assert section.body.currentWidget() is section.grid
        assert section.browse_skeleton.is_animating() is False
        # Every single rendered card MUST belong strictly to wikimedia_comics (zero cross-source leak!)
        rendered_sources = {section.grid.item(i).data(cs_mod._DATA).source for i in range(section.grid.count())}
        assert rendered_sources == {"wikimedia_comics"}

        # Cycle through every one of the 8 non-OPDS sources and verify strict source isolation
        for key in (k for k in all_keys if k != "opds_pse"):
            section.select_online_source(key)
            assert _wait_until(qapp, lambda: section._worker is None and section.grid.count() == 4)
            card_sources = {section.grid.item(i).data(cs_mod._DATA).source for i in range(section.grid.count())}
            assert card_sources == {key}, f"Cross-source leak on {key}: got {card_sources}"
            assert section.opds_bar.isVisible() is False

        # Switch to opds_pse -> shows inline OPDS bar & guided empty state before URL is configured
        section.select_online_source("opds_pse")
        qapp.processEvents()
        assert section.opds_bar.isVisible() is True
        assert section.body.currentWidget() is section.empty
        assert "OPDS" in section.empty.title_lbl.text()

        # Attempt SSRF loopback OPDS URL in UI -> blocked cleanly, 0 crash
        assert section.set_opds_url("http://127.0.0.1:8080/opds") is False
        assert "不安全" in section.state.label.text() or "公网" in section.state.label.text()

        # Connect valid public OPDS URL -> loads OPDS-PSE catalog items!
        section.opds_url_edit.setText("https://opds.example.org/catalog")
        section.opds_connect_btn.click()
        assert _wait_until(qapp, lambda: section._worker is None and section.grid.count() == 2)
        opds_sources = {section.grid.item(i).data(cs_mod._DATA).source for i in range(section.grid.count())}
        assert opds_sources == {"opds_pse"}
    finally:
        section.shutdown()
        # Verify zero orphan top-level popups remain visible
        orphan_popups = [
            w for w in qapp.topLevelWidgets()
            if w.isVisible() and (isinstance(w, QMenu) or w.objectName() == "comicPageJumpPopup")
        ]
        assert orphan_popups == []
        section.close()
        section.deleteLater()
        _flush_qt(qapp)


# =========================================================================== 5. Viewport [page-1..page+4] Prefetch & Resume


def test_comic_reader_viewport_prefetch_minus1_to_plus4_and_exact_chapter_page_restore(
    qapp: QApplication, tmp_path: Path
) -> None:
    wt, md, extras = _build_9_stub_sources()
    store = ComicStore(tmp_path / "s22_reader_db")
    section = ComicSection(store=store, online=md, webtoon=wt, extra_sources=extras)
    section.resize(1040, 720)
    section.show()
    qapp.processEvents()
    try:
        # Open peppercarrot (strip mode) -> Chapter 2 at page index 6
        section.select_online_source("peppercarrot")
        assert _wait_until(qapp, lambda: section._worker is None and section.grid.count() == 4)
        work_item = section.grid.item(0).data(cs_mod._DATA)
        section._open_item(work_item, read=False)
        assert _wait_until(qapp, lambda: section._worker is None and section.list.count() == 3)

        ch2 = section.list.item(1).data(cs_mod._DATA)
        section._open_chapter_from_list(ch2)
        assert _wait_until(qapp, lambda: section.stack.currentWidget() is section.reader)

        canvas = section.reader.canvas
        assert canvas.mode == "strip"
        canvas.goto(6)
        qapp.processEvents()

        # Verify [page-1 .. page+4] = [5, 6, 7, 8, 9, 10] are ALL inside prefetch_window and asynchronously pre-decoded!
        win = set(canvas.prefetch_window())
        assert {5, 6, 7, 8, 9, 10}.issubset(win), f"Expected [5..10] in prefetch window, got {sorted(win)}"
        assert _wait_until(
            qapp,
            lambda: all(canvas.cached_pixmap(idx) is not None for idx in range(5, 11)),
            timeout_s=5.0,
        )
        assert canvas.texture_cache_count() <= canvas.texture_cache_max_pages

        # Continuous strip scrolling 6 -> 7 -> 8 -> 9 -> 10: every page is ALREADY decoded (zero blank wait!)
        for nxt_idx in (7, 8, 9, 10):
            assert canvas.cached_pixmap(nxt_idx) is not None, f"Page {nxt_idx} was not pre-decoded before scroll!"
            canvas.goto(nxt_idx)
            qapp.processEvents()
            ahead_4 = min(len(canvas.pages) - 1, nxt_idx + 4)
            assert _wait_until(qapp, lambda target=ahead_4: canvas.cached_pixmap(target) is not None)

        # Open page-jump popup to confirm teardown hides & destroys it with zero orphan popup
        section.reader.open_page_jump()
        qapp.processEvents()
        assert section.reader._jump_popup is not None and section.reader._jump_popup.isVisible()

        # Flush progress at Chapter 2, Page index 10 (Page 11/16), then close reader and switch sources
        section.reader.flush()
        section._close_reader()
        section._back_to_browse()
        section.select_online_source("archive_manga")
        assert _wait_until(qapp, lambda: section._worker is None and section.grid.count() == 4)

        # Re-open work_item and click Continue -> MUST restore exact Chapter ID (ch2.id) and exact Page index 10!
        section._open_item(work_item, read=False)
        assert _wait_until(qapp, lambda: section._worker is None and section.list.count() == 3)
        assert "继续" in section.read_button.text() and "第 11 页" in section.read_button.text()
        section.read_button.click()
        assert _wait_until(qapp, lambda: section.stack.currentWidget() is section.reader)
        assert section._chapter is not None and section._chapter.id == ch2.id
        assert section.reader.canvas.current == 10
    finally:
        section.shutdown()
        section.close()
        section.deleteLater()
        _flush_qt(qapp)


# =========================================================================== 6. 4-Theme WCAG >= 4.5:1 & Visual Proof PNGs


@pytest.mark.parametrize("theme_name", STUDIO_THEMES)
def test_comic_section_and_reader_4_theme_wcag_contrast(
    qapp: QApplication, tmp_path: Path, theme_name: str
) -> None:
    studio_theme.apply(theme_name, app=qapp, reduced_motion=True)
    wt, md, extras = _build_9_stub_sources()
    section = ComicSection(
        store=ComicStore(tmp_path / f"theme_{theme_name}"),
        online=md,
        webtoon=wt,
        extra_sources=extras,
    )
    section.resize(1160, 740)
    section.show()
    qapp.processEvents()
    try:
        bg_c = studio_theme.color("bg")
        grid_fg = _extract_qss_color(section.grid.styleSheet(), "QListWidget#comicPosterGrid", "color")
        list_fg = _extract_qss_color(section.list.styleSheet(), "QListWidget#comicChapterList", "color")
        credit_fg = _extract_qss_color(section.credit.styleSheet(), "QLabel", "color")
        combo_qss = section.source_combo.styleSheet()
        combo_bg = _extract_qss_color(combo_qss, "QComboBox#comicOnlineSourceCombo", "background")
        combo_fg = _extract_qss_color(combo_qss, "QComboBox#comicOnlineSourceCombo", "color")
        opds_qss = section.opds_bar.styleSheet()
        opds_bg = _extract_qss_color(opds_qss, "QFrame#comicOpdsBar", "background")
        opds_lbl_fg = _extract_qss_color(opds_qss, "QFrame#comicOpdsBar QLabel", "color")
        opds_btn_bg = _extract_qss_color(opds_qss, "QFrame#comicOpdsBar QPushButton#comicOpdsConnectBtn", "background")
        opds_btn_fg = _extract_qss_color(opds_qss, "QFrame#comicOpdsBar QPushButton#comicOpdsConnectBtn", "color")

        assert _wcag_ratio(grid_fg, bg_c) >= 4.5, f"{theme_name}: grid text contrast < 4.5"
        assert _wcag_ratio(list_fg, bg_c) >= 4.5, f"{theme_name}: chapter list contrast < 4.5"
        assert _wcag_ratio(credit_fg, bg_c) >= 4.5, f"{theme_name}: credit contrast < 4.5"
        assert _wcag_ratio(combo_fg, combo_bg) >= 4.5, f"{theme_name}: source combo contrast < 4.5"
        assert _wcag_ratio(opds_lbl_fg, opds_bg) >= 4.5, f"{theme_name}: OPDS label contrast < 4.5"
        assert _wcag_ratio(opds_btn_fg, opds_btn_bg) >= 4.5, f"{theme_name}: OPDS button contrast < 4.5"

        # Reader bar & placeholder WCAG >= 4.5:1
        reader: ComicReader = section.reader
        bar_qss = reader.bar.styleSheet()
        bar_bg = _extract_qss_color(bar_qss, "#comicReaderBar", "background")
        bar_fg = _extract_qss_color(bar_qss, "#comicReaderBar QPushButton", "color")
        assert _wcag_ratio(bar_fg, bar_bg) >= 4.5, f"{theme_name}: reader toolbar contrast < 4.5"
        assert _wcag_ratio(cr_mod._placeholder_text_color(), studio_theme.color("card2")) >= 4.5
    finally:
        section.shutdown()
        section.close()
        section.deleteLater()
        _flush_qt(qapp)


def test_capture_s22_obsidian_and_alabaster_screenshots(qapp: QApplication, tmp_path: Path) -> None:
    SCREENS_DIR.mkdir(parents=True, exist_ok=True)
    palettes = (
        ("#1d4ed8", "#0f172a", "中文漫"),
        ("#7c3aed", "#1e1b4b", "全彩奇幻"),
        ("#0f766e", "#042f2e", "日漫馆藏"),
        ("#b45309", "#451a03", "黄金经典"),
        ("#be123c", "#4c0519", "极客条漫"),
        ("#0369a1", "#082f49", "公版绘卷"),
    )
    showcase_cards = [
        ("葬送的芙莉莲 · 汉化连载", "MangaDex 中文 · 第 142 话"),
        ("小辣椒与胡萝卜 · 全彩合集", "简体中文 · 共 39 集"),
        ("银河铁道插画设定集", "Archive 日漫库 · IIIF 高清"),
        ("Golden Age Sci-Fi Tales", "Archive 欧美漫 · 1954"),
        ("xkcd 第 134 卷 (#3326–#3336)", "官方 JSON · 极客条漫"),
        ("葛饰北斋 · 北斋漫画初编", "维基公版漫画 · 56 页"),
    ]

    cover_map: dict[str, bytes] = {}
    items: list[ComicItem] = []
    for idx, ((title, sub), (c1, c2, badge)) in enumerate(zip(showcase_cards, palettes), 1):
        url = f"https://cdn.example.org/showcase/{idx}.png"
        cover_map[url] = _poster_png(title.split(" · ")[0], c1, c2, badge)
        items.append(ComicItem("mangadex_zh", f"show-{idx}", title, url, sub))

    wt, md, extras = _build_9_stub_sources()
    showcase_src = extras["mangadex_zh"]
    showcase_src.search = lambda _q, p, _c: ComicPage(items, p, True, 96)
    showcase_src.cover = lambda u, _c: cover_map.get(u, showcase_src._cover_png)

    studio_theme.apply("obsidian", app=qapp, reduced_motion=True)
    section = ComicSection(
        store=ComicStore(tmp_path / "shot_db"),
        online=md,
        webtoon=wt,
        extra_sources=extras,
    )
    section.resize(1240, 780)
    section.show()
    try:
        section.resize(1240, 780)
        section.select_online_source("mangadex_zh")
        assert _wait_until(qapp, lambda: section._worker is None and section.grid.count() == len(items))
        assert _wait_until(qapp, lambda: len(section._cover_icons) >= len(items))
        qapp.processEvents()

        obs_path = SCREENS_DIR / "S22_comic_obsidian.png"
        pix_obs = section.grab()
        assert not pix_obs.isNull() and pix_obs.width() == 1240 and pix_obs.height() == 780
        assert pix_obs.save(str(obs_path), "PNG")

        studio_theme.apply("alabaster", app=qapp, reduced_motion=True)
        section.resize(1240, 780)
        qapp.processEvents()
        # Re-populate cover icons if needed and repaint cleanly
        section._want_covers()
        qapp.processEvents()

        ala_path = SCREENS_DIR / "S22_comic_alabaster.png"
        pix_ala = section.grab()
        assert not pix_ala.isNull() and pix_ala.width() == 1240 and pix_ala.height() == 780
        assert pix_ala.save(str(ala_path), "PNG")

        assert obs_path.is_file() and obs_path.stat().st_size > 25_000
        assert ala_path.is_file() and ala_path.stat().st_size > 25_000
        assert pix_obs.toImage() != pix_ala.toImage()
    finally:
        section.shutdown()
        section.close()
        section.deleteLater()
        _flush_qt(qapp)
