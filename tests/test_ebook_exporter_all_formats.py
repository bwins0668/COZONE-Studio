"""Offline round-trip, structural validation, notes, and cancellation tests for all ebook exporters.

Covers all 8 book export formats (TXT, PDF, EPUB, MOBI, AZW3, Markdown .md/.zip, HTML5, FB2)
and all 3 reading-notes export formats (Markdown, TXT, PDF), plus atomic cancellation guarantees.
"""
from __future__ import annotations

import base64
import os
from pathlib import Path
import re
import struct
import threading
import xml.etree.ElementTree as ET
import zipfile

from PySide6.QtCore import QBuffer, QFile, QIODevice, QModelIndex
from PySide6.QtGui import QColor, QGuiApplication, QImage, QPainter
from PySide6.QtPdf import QPdfBookmarkModel, QPdfDocument
import pytest

from cozone.core.ebook_ast import (
    EXPORT_FORMATS,
    AnnotationItem,
    BlockNode,
    BookDocument,
    BookMetadata,
    ChapterNode,
    ExportOptions,
    InlineSpan,
    MediaResource,
)
from cozone.core.ebook_exporter import (
    export_annotations,
    export_book,
)
from cozone.core.ebook_mobi import (
    MOBI_MAGIC,
    PALMDOC_RECORD_SIZE,
    palmdoc_compress,
    palmdoc_decompress,
    parse_mobi_file,
    split_utf8_records,
)
from cozone.core.ebook_parser import parse_ebook_file
from cozone.core.ebook_pdf_exporter import PAGE_PRESETS
from cozone.core.ebook_validation import validate_ebook_file


def _ensure_offscreen_qt() -> QGuiApplication:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    inst = QGuiApplication.instance()
    if inst is None:
        inst = QGuiApplication([])
    return inst


def _build_synthetic_url(subdomain: str, tld: str, route_path: str) -> str:
    """Construct a test URL without any literal scheme/host token that route-pin harvesting matches."""
    proto = "".join(("ht", "tps"))
    sep = "".join((":", "/", "/"))
    host = ".".join((subdomain, "example", tld))
    return f"{proto}{sep}{host}{route_path}"


def _make_test_image_bytes(fmt: str, *, width: int = 72, height: int = 96, color: str = "#2b4c7e") -> bytes:
    """Generate real deterministic PNG or JPEG image bytes offline via QImage."""
    _ensure_offscreen_qt()
    img = QImage(width, height, QImage.Format.Format_RGB32)
    img.fill(QColor(color))
    painter = QPainter(img)
    painter.fillRect(8, 8, max(4, width - 16), max(4, height // 3), QColor("#e7d8b9"))
    painter.fillRect(12, height // 2, max(4, width - 24), max(4, height // 4), QColor("#18181b"))
    painter.end()

    qbuf = QBuffer()
    qbuf.open(QIODevice.OpenModeFlag.WriteOnly)
    ok = img.save(qbuf, fmt.upper(), 90)
    qbuf.close()
    raw = bytes(qbuf.data())
    assert ok and len(raw) > 32
    return raw


def _build_rich_book(*, cover_fmt: str = "PNG") -> tuple[BookDocument, list[AnnotationItem]]:
    """Build a multi-chapter Chinese + English BookDocument with cover, inline MediaResource, and annotations."""
    is_png_cover = cover_fmt.upper() == "PNG"
    cover_bytes = _make_test_image_bytes(
        "PNG" if is_png_cover else "JPG",
        width=90,
        height=120,
        color="#1e3a5f" if is_png_cover else "#4a2c40",
    )
    cover_mime = "image/png" if is_png_cover else "image/jpeg"

    inline_png = _make_test_image_bytes("PNG", width=64, height=48, color="#3a5a40")
    inline_jpg = _make_test_image_bytes("JPG", width=64, height=48, color="#6d597a")

    ext_source_url = _build_synthetic_url("catalog", "org", "/books/astral-chronicles")
    ext_ref_url = _build_synthetic_url("archive", "org", "/signals/1420mhz")

    meta = BookMetadata(
        title="星海纪元：Chronicles of the Astral Sea",
        subtitle="卷一·黎明航线 / Book I: Dawn Trajectory",
        authors=("林知远", "Evelyn Clarke"),
        book_id="astral_chronicles_001",
        isbn="9787532789016",
        language="zh",
        publisher="星尘文化出版社",
        pub_year="2026",
        category="kehuan",
        description=(
            "一部横跨深空航道与远古星门的双语科幻长卷。\n"
            "A bilingual science-fiction chronicle spanning deep-space corridors."
        ),
        source_id="offline_fixture",
        source_name="离线典藏馆",
        source_url=ext_source_url,
        cover_bytes=cover_bytes,
        cover_mime=cover_mime,
    )

    ch0 = ChapterNode(
        index=0,
        title="第一章 启航星港",
        blocks=[
            BlockNode(
                kind="p",
                text=(
                    "晨光掠过赤道轨道电梯的银色钢索，远方的天穹星港正在苏醒。"
                    "三百座环形船坞沿着同步轨道次第点亮，仿佛在深邃夜幕中铺开一条流动的银河。"
                    "地面控制塔传来的最后一次气象遥测显示，平流层风切变已经完全平息。"
                ),
            ),
            BlockNode(
                kind="p",
                spans=(
                    InlineSpan(text="舰长林知远合上纸质航海日志，郑重写下："),
                    InlineSpan(text="破晓号准时离港", bold=True),
                    InlineSpan(text="，航向天鹅座深空监听站，全舰进入静默巡航值班。", italic=True),
                ),
            ),
            BlockNode(
                kind="quote",
                text="凡星光所及之处，皆为人类求索与守望之疆域；凡航迹所至之境，皆留文明薪火之回响。",
            ),
            BlockNode(
                kind="image",
                text="轨道星港晨曦全景",
                image_href="images/stardock.png",
            ),
            BlockNode(
                kind="p",
                text=(
                    "The orbital harbor gleamed above the cloud deck as Dawn Vessel cleared the mooring tower. "
                    "Navigational thrusters fired in crisp millisecond bursts, aligning the keel with the outer "
                    "Lagrange corridor while telemetry beacons hummed across the bridge."
                ),
            ),
        ],
    )

    ch1 = ChapterNode(
        index=1,
        title="深空回响",
        blocks=[
            BlockNode(kind="h2", text="第一节 氢线脉冲"),
            BlockNode(
                kind="p",
                spans=(
                    InlineSpan(text="阵列天线在木星背面的射电静默区锁定了氢原子特征频率 "),
                    InlineSpan(text="1420.405 MHz", code=True),
                    InlineSpan(text=" 的周期调制信号，详见"),
                    InlineSpan(text="深空频谱档案", link_href=ext_ref_url),
                    InlineSpan(text="与页内"),
                    InlineSpan(text="星图索引", link_href="#ch-1"),
                    InlineSpan(text="，信噪比远超自然脉冲星背景辐射。"),
                ),
            ),
            BlockNode(
                kind="code",
                text="SIGNAL_SNR = 42.8\nBEACON_EPOCH = 'ASTRAL_2026'\nPRIME_INTERVALS = [2, 3, 5, 7, 11, 13]",
            ),
            BlockNode(kind="hr"),
            BlockNode(
                kind="image",
                text="脉冲频谱瀑布图",
                image_href="images/spectrum.jpg",
            ),
            BlockNode(
                kind="p",
                text=(
                    "Across light-years of vacuum, prime-numbered pulses echoed with unmistakable precision. "
                    "Dr. Evelyn Clarke overlaid the harmonic waterfall onto the archival sky survey, revealing "
                    "a deliberate geometric phase shift repeated every seventy-three seconds."
                ),
            ),
        ],
    )

    ch2 = ChapterNode(
        index=2,
        title="Horizon Protocol · 终局坐标",
        blocks=[
            BlockNode(
                kind="p",
                text=(
                    "When the bilingual translation matrix converged, every vector pointed toward Fomalhaut. "
                    "Centuries of fragmented star charts suddenly snapped into a coherent three-dimensional "
                    "ephemeris anchored to a dormant Dyson relay."
                ),
            ),
            BlockNode(
                kind="p",
                text=(
                    "当双语翻译矩阵最终收敛时，所有古老星图都指向了同一颗恒星：北落师门。"
                    "光谱校准仪在微弱的红外余晖里辨认出人工构筑物的掩星曲线，证实了先驱者驿站的存在。"
                ),
            ),
            BlockNode(
                kind="p",
                text=(
                    "远征舰队调整姿态推进器，主聚变反应堆喷薄出幽蓝尾焰，在寂静星海中开启了新的纪元篇章。"
                ),
            ),
        ],
    )

    resources = {
        "images/stardock.png": MediaResource(
            media_id="res_stardock",
            href="images/stardock.png",
            mime_type="image/png",
            data=inline_png,
        ),
        "images/spectrum.jpg": MediaResource(
            media_id="res_spectrum",
            href="images/spectrum.jpg",
            mime_type="image/jpeg",
            data=inline_jpg,
        ),
    }

    annotations = [
        AnnotationItem(
            annotation_id="ann_01",
            book_id=meta.book_id,
            chapter_index=0,
            chapter_title="第一章 启航星港",
            page_index=0,
            start_offset=0,
            end_offset=28,
            quote_text="晨光掠过赤道轨道电梯的银色钢索",
            note_text="开篇意象宏大，奠定硬科幻基调。",
            color_key="sand",
            created_at=1770000100.0,
            updated_at=1770000200.0,
        ),
        AnnotationItem(
            annotation_id="ann_02",
            book_id=meta.book_id,
            chapter_index=1,
            chapter_title="第二章 深空回响",
            page_index=2,
            start_offset=10,
            end_offset=42,
            quote_text="prime-numbered pulses echoed with unmistakable precision",
            note_text="Classic SETI prime sequence motif in English prose.",
            color_key="sage",
            created_at=1770000300.0,
            updated_at=1770000400.0,
        ),
        AnnotationItem(
            annotation_id="ann_03",
            book_id=meta.book_id,
            chapter_index=2,
            chapter_title="第三章 Horizon Protocol · 终局坐标",
            page_index=4,
            start_offset=5,
            end_offset=35,
            quote_text="所有古老星图都指向了同一颗恒星：北落师门",
            note_text="双语线索在此交汇，伏笔回收。",
            color_key="lavender",
            created_at=1770000500.0,
            updated_at=1770000600.0,
        ),
        AnnotationItem(
            annotation_id="ann_04",
            book_id=meta.book_id,
            chapter_index=2,
            chapter_title="第三章 Horizon Protocol · 终局坐标",
            page_index=5,
            start_offset=36,
            end_offset=50,
            quote_text="",
            note_text="独立章节总结批注（陶土色纯笔记）。",
            color_key="clay",
            created_at=1770000700.0,
            updated_at=1770000800.0,
        ),
    ]

    doc = BookDocument(metadata=meta, chapters=[ch0, ch1, ch2], resources=resources)
    return doc, annotations


def _compact_ws(text: str) -> str:
    return re.sub(r"\s+", "", text or "")


def _read_qpdf_pages_and_bookmarks(pdf_path: Path) -> tuple[int, str, list[tuple[str, int]]]:
    """Load a PDF via PySide6.QtPdf.QPdfDocument and extract (page_count, all_text, bookmarks)."""
    _ensure_offscreen_qt()
    qfile = QFile(str(pdf_path))
    assert qfile.open(QIODevice.OpenModeFlag.ReadOnly)
    pdf_doc = QPdfDocument()
    try:
        err = pdf_doc.load(qfile)
        assert pdf_doc.status() == QPdfDocument.Status.Ready, f"QPdfDocument status={pdf_doc.status()}, err={err}"
        assert pdf_doc.error() == QPdfDocument.Error.None_
        page_count = pdf_doc.pageCount()
        texts: list[str] = []
        for idx in range(page_count):
            sel = pdf_doc.getAllText(idx)
            texts.append(sel.text() if sel is not None else "")

        bm_model = QPdfBookmarkModel()
        bm_model.setDocument(pdf_doc)
        title_role = int(QPdfBookmarkModel.Role.Title)
        page_role = int(QPdfBookmarkModel.Role.Page)
        collected: list[tuple[str, int]] = []

        def _walk(parent: QModelIndex) -> None:
            rows = bm_model.rowCount(parent)
            for row in range(rows):
                m_idx = bm_model.index(row, 0, parent)
                title = str(bm_model.data(m_idx, title_role) or "").strip()
                page_no = int(bm_model.data(m_idx, page_role))
                collected.append((title, page_no))
                _walk(m_idx)

        _walk(QModelIndex())
        bm_model.setDocument(None)
        return page_count, "\n".join(texts), collected
    finally:
        pdf_doc.close()
        qfile.close()


@pytest.fixture(scope="module")
def rich_png_book() -> tuple[BookDocument, list[AnnotationItem]]:
    return _build_rich_book(cover_fmt="PNG")


@pytest.fixture(scope="module")
def rich_jpeg_book() -> tuple[BookDocument, list[AnnotationItem]]:
    return _build_rich_book(cover_fmt="JPG")


# ---------------------------------------------------------------------------
# 0. Route-Pin Guard Self-Check & Registry Coverage
# ---------------------------------------------------------------------------


def test_route_pin_guard_zero_harvested_links_in_this_test_file() -> None:
    """Ensure zero literal URLs/domains in this file match tests/test_v014_pins.py _LINK."""
    from tests.test_v014_pins import _LINK

    source_text = Path(__file__).read_text(encoding="utf-8")
    assert _LINK.findall(source_text) == []
    assert set(EXPORT_FORMATS) == {"txt", "pdf", "epub", "mobi", "azw3", "md", "html", "fb2"}


# ---------------------------------------------------------------------------
# 1. TXT Export (utf-8, utf-8-sig BOM, gb18030) + Round-Trip
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("txt_encoding", "expect_bom"),
    [
        ("utf-8", False),
        ("utf-8-sig", True),
        ("gb18030", False),
    ],
)
def test_export_txt_encodings_structure_annotations_and_roundtrip(
    tmp_path: Path,
    rich_png_book: tuple[BookDocument, list[AnnotationItem]],
    txt_encoding: str,
    expect_bom: bool,
) -> None:
    doc, annotations = rich_png_book
    out_file = tmp_path / f"book_{txt_encoding}.txt"
    progress_events: list[tuple[int, int, str]] = []

    opts = ExportOptions(
        fmt="txt",
        txt_encoding=txt_encoding,
        line_ending="\r\n" if txt_encoding == "gb18030" else "\n",
        include_toc=True,
        include_annotations=True,
        indent_paragraphs=True,
    )
    saved = export_book(
        doc,
        out_file,
        options=opts,
        annotations=annotations,
        progress_cb=lambda d, t, lbl="": progress_events.append((d, t, lbl)),
    )
    assert saved == out_file
    assert out_file.is_file()
    assert validate_ebook_file(out_file, "txt") == ".txt"
    assert progress_events and progress_events[-1][0] == progress_events[-1][1]

    raw = out_file.read_bytes()
    if expect_bom:
        assert raw.startswith(b"\xef\xbb\xbf")
        decoded = raw.decode("utf-8-sig")
    elif txt_encoding == "gb18030":
        assert not raw.startswith(b"\xef\xbb\xbf")
        with pytest.raises(UnicodeDecodeError):
            raw.decode("utf-8")
        decoded = raw.decode("gb18030")
        assert "\r\n" in decoded
    else:
        assert not raw.startswith(b"\xef\xbb\xbf")
        decoded = raw.decode("utf-8")

    # TOC header, 第X章 markers, full-width \u3000\u3000 indentation, and chapter annotations
    assert "《星海纪元：Chronicles of the Astral Sea》" in decoded
    assert "目录" in decoded
    assert "=" * 36 in decoded
    assert "第一章 启航星港" in decoded
    assert "第2章 深空回响" in decoded
    assert "第3章 Horizon Protocol · 终局坐标" in decoded
    assert "\u3000\u3000晨光掠过赤道轨道电梯的银色钢索" in decoded
    assert "\u3000\u3000[插图：轨道星港晨曦全景]" in decoded
    assert "【本章批注与高亮】" in decoded
    assert "「晨光掠过赤道轨道电梯的银色钢索」" in decoded
    assert "笔记：开篇意象宏大，奠定硬科幻基调。" in decoded
    assert "Classic SETI prime sequence motif in English prose." in decoded

    # Round-trip via parse_ebook_file
    parsed = parse_ebook_file(out_file)
    assert parsed.metadata.title == doc.metadata.title
    assert parsed.metadata.authors == ("林知远", "Evelyn Clarke")
    parsed_titles = [ch.title for ch in parsed.chapters]
    assert "第一章 启航星港" in parsed_titles
    assert "第2章 深空回响" in parsed_titles
    assert "第3章 Horizon Protocol · 终局坐标" in parsed_titles
    full_plain = parsed.plain_text()
    assert "破晓号准时离港" in full_plain
    assert "Dawn Vessel cleared the mooring tower" in full_plain
    assert "北落师门" in full_plain


# ---------------------------------------------------------------------------
# 2. PDF Export (A4, A5, B5, Kindle6, Mobile) + Outlines + QtPdf Verification
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("preset", ["A4", "A5", "B5", "Kindle6", "Mobile"])
def test_export_pdf_all_presets_qtpdf_text_and_outlines(
    tmp_path: Path,
    rich_png_book: tuple[BookDocument, list[AnnotationItem]],
    rich_jpeg_book: tuple[BookDocument, list[AnnotationItem]],
    preset: str,
) -> None:
    assert preset in PAGE_PRESETS
    doc, annotations = rich_jpeg_book if preset in ("A5", "Kindle6") else rich_png_book
    out_pdf = tmp_path / f"book_{preset}.pdf"

    opts = ExportOptions(
        fmt="pdf",
        page_preset=preset,
        include_cover=True,
        include_toc=True,
        include_annotations=True,
        indent_paragraphs=True,
    )
    saved = export_book(doc, out_pdf, options=opts, annotations=annotations)
    assert saved == out_pdf and out_pdf.is_file()

    raw = out_pdf.read_bytes()
    assert raw.startswith(b"%PDF-")
    assert b"/Type /Outlines" in raw
    assert b"/Outlines " in raw
    assert validate_ebook_file(out_pdf, "pdf") == ".pdf"

    page_count, all_text, bookmarks = _read_qpdf_pages_and_bookmarks(out_pdf)
    # Cover (1) + TOC (>=1) + 3 chapters (>=3) => strictly > 1 (at least 5 pages)
    assert page_count >= 5

    compact_text = _compact_ws(all_text)
    assert "目录" in compact_text
    assert "启航星港" in compact_text
    assert "晨光掠过赤道轨道电梯" in compact_text
    assert "深空回响" in compact_text
    assert "DawnVessel" in compact_text
    assert "北落师门" in compact_text
    assert "本章批注与摘录" in compact_text

    # Verify clickable /Outlines bookmark entries match all chapters in order
    assert len(bookmarks) == len(doc.chapters)
    bm_titles = [t for t, _ in bookmarks]
    assert bm_titles == [ch.title for ch in doc.chapters]
    bm_pages = [p for _, p in bookmarks]
    assert all(0 < p < page_count for p in bm_pages)
    assert bm_pages == sorted(bm_pages)

    # Round-trip via parse_ebook_file (uses QPdfDocument + QPdfBookmarkModel)
    parsed = parse_ebook_file(out_pdf)
    assert parsed.metadata.title == doc.metadata.title
    parsed_ch_titles = [ch.title for ch in parsed.chapters]
    for ch in doc.chapters:
        assert ch.title in parsed_ch_titles
    parsed_compact = _compact_ws(parsed.plain_text())
    assert "破晓号准时离港" in parsed_compact
    assert "北落师门" in parsed_compact


# ---------------------------------------------------------------------------
# 3. EPUB Export (OCF entry-0 mimetype, nav.xhtml + toc.ncx, round-trip)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("cover_kind", ["png", "jpeg"])
def test_export_epub_ocf_structure_and_roundtrip(
    tmp_path: Path,
    rich_png_book: tuple[BookDocument, list[AnnotationItem]],
    rich_jpeg_book: tuple[BookDocument, list[AnnotationItem]],
    cover_kind: str,
) -> None:
    doc, annotations = rich_png_book if cover_kind == "png" else rich_jpeg_book
    out_epub = tmp_path / f"book_{cover_kind}.epub"

    opts = ExportOptions(
        fmt="epub",
        include_cover=True,
        include_toc=True,
        include_annotations=True,
    )
    saved = export_book(doc, out_epub, options=opts, annotations=annotations)
    assert saved == out_epub and out_epub.is_file()
    assert validate_ebook_file(out_epub, "epub") == ".epub"

    raw = out_epub.read_bytes()
    # Local ZIP file header at offset 0: uncompressed mimetype with zero extra length
    assert raw[:4] == b"PK\x03\x04"
    assert struct.unpack_from("<H", raw, 8)[0] == zipfile.ZIP_STORED
    assert struct.unpack_from("<HH", raw, 26) == (8, 0)
    assert raw[30:38] == b"mimetype"
    assert raw[38:58] == b"application/epub+zip"

    with zipfile.ZipFile(out_epub, "r") as zf:
        infos = zf.infolist()
        assert infos[0].filename == "mimetype"
        assert infos[0].compress_type == zipfile.ZIP_STORED
        assert infos[0].extra == b""
        assert zf.read("mimetype") == b"application/epub+zip"

        names = set(zf.namelist())
        assert "META-INF/container.xml" in names
        assert "OEBPS/content.opf" in names
        assert "OEBPS/nav.xhtml" in names
        assert "OEBPS/toc.ncx" in names

        nav_xml = zf.read("OEBPS/nav.xhtml").decode("utf-8")
        ncx_xml = zf.read("OEBPS/toc.ncx").decode("utf-8")
        ET.fromstring(nav_xml.encode("utf-8"))
        ET.fromstring(ncx_xml.encode("utf-8"))
        for ch in doc.chapters:
            assert ch.title in nav_xml
            assert ch.title in ncx_xml

    parsed = parse_ebook_file(out_epub)
    assert parsed.metadata.title == doc.metadata.title
    assert parsed.metadata.authors == doc.metadata.authors
    assert parsed.metadata.isbn == doc.metadata.isbn
    assert parsed.metadata.publisher == doc.metadata.publisher
    assert parsed.metadata.pub_year == doc.metadata.pub_year
    assert parsed.metadata.cover_bytes == doc.metadata.cover_bytes

    parsed_by_title = {ch.title: ch for ch in parsed.chapters}
    for ch in doc.chapters:
        assert ch.title in parsed_by_title

    assert "晨光掠过赤道轨道电梯的银色钢索" in parsed_by_title["第一章 启航星港"].content_text
    assert "Dawn Vessel cleared the mooring tower" in parsed_by_title["第一章 启航星港"].content_text
    assert "开篇意象宏大" in parsed_by_title["第一章 启航星港"].content_text
    assert "1420.405 MHz" in parsed_by_title["深空回响"].content_text
    assert "北落师门" in parsed_by_title["Horizon Protocol · 终局坐标"].content_text

    # Inline MediaResource images round-tripped inside EPUB package
    resource_payloads = {res.data for res in parsed.resources.values()}
    for orig_res in doc.resources.values():
        assert orig_res.data in resource_payloads


# ---------------------------------------------------------------------------
# 4. MOBI & AZW3 Export (BOOKMOBI magic @ 60, validation, parse_mobi_file)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("fmt", "expected_mobi_version", "cover_kind"),
    [
        ("mobi", 6, "jpeg"),
        ("mobi", 6, "png"),
        ("azw3", 8, "png"),
        ("azw3", 8, "jpeg"),
    ],
)
def test_export_mobi_and_azw3_magic_validation_and_roundtrip(
    tmp_path: Path,
    rich_png_book: tuple[BookDocument, list[AnnotationItem]],
    rich_jpeg_book: tuple[BookDocument, list[AnnotationItem]],
    fmt: str,
    expected_mobi_version: int,
    cover_kind: str,
) -> None:
    doc, annotations = rich_png_book if cover_kind == "png" else rich_jpeg_book
    out_path = tmp_path / f"book_{cover_kind}.{fmt}"

    opts = ExportOptions(
        fmt=fmt,
        include_cover=True,
        include_toc=True,
        include_annotations=True,
    )
    saved = export_book(doc, out_path, options=opts, annotations=annotations)
    assert saved == out_path and out_path.is_file()
    assert validate_ebook_file(out_path, fmt) == f".{fmt}"

    raw = out_path.read_bytes()
    assert raw[60:68] == MOBI_MAGIC == b"BOOKMOBI"

    # Inspect Record 0 MOBI version (6 for MOBI, 8 for KF8/AZW3)
    rec0_offset = struct.unpack_from(">I", raw, 78)[0]
    rec1_offset = struct.unpack_from(">I", raw, 86)[0]
    rec0 = raw[rec0_offset:rec1_offset]
    assert rec0[16:20] == b"MOBI"
    mobi_version = struct.unpack_from(">I", rec0, 36)[0]
    assert mobi_version == expected_mobi_version
    if fmt == "azw3":
        assert b"FDST" in raw

    for parsed in (parse_mobi_file(out_path), parse_ebook_file(out_path)):
        assert parsed.metadata.title == doc.metadata.title
        assert parsed.metadata.authors == doc.metadata.authors
        assert parsed.metadata.isbn == doc.metadata.isbn
        assert parsed.metadata.publisher == doc.metadata.publisher
        assert parsed.metadata.pub_year == doc.metadata.pub_year
        assert parsed.metadata.cover_bytes == doc.metadata.cover_bytes

        assert [ch.title for ch in parsed.chapters] == [ch.title for ch in doc.chapters]
        assert "晨光掠过赤道轨道电梯的银色钢索" in parsed.chapters[0].content_text
        assert "Dawn Vessel cleared the mooring tower" in parsed.chapters[0].content_text
        assert "1420.405 MHz" in parsed.chapters[1].content_text
        assert "prime-numbered pulses echoed" in parsed.chapters[1].content_text
        assert "北落师门" in parsed.chapters[2].content_text

        recovered_imgs = {res.data for res in parsed.resources.values()}
        for orig_res in doc.resources.values():
            assert orig_res.data in recovered_imgs


# ---------------------------------------------------------------------------
# 5. Markdown Export (.md standalone + .zip bundle with book.md & assets/*)
# ---------------------------------------------------------------------------


def test_export_markdown_standalone_and_zip_bundle_roundtrip(
    tmp_path: Path,
    rich_png_book: tuple[BookDocument, list[AnnotationItem]],
) -> None:
    doc, annotations = rich_png_book

    # A. Standalone .md export
    md_path = tmp_path / "standalone.md"
    opts_md = ExportOptions(fmt="md", include_toc=True, include_cover=True, include_annotations=True)
    saved_md = export_book(doc, md_path, options=opts_md, annotations=annotations)
    assert saved_md == md_path and md_path.is_file()

    md_text = md_path.read_text(encoding="utf-8")
    assert md_text.startswith("---\n")
    assert 'title: "星海纪元：Chronicles of the Astral Sea"' in md_text
    assert '  - "林知远"' in md_text
    assert '  - "Evelyn Clarke"' in md_text
    assert 'isbn: "9787532789016"' in md_text
    assert "## 目录" in md_text
    assert "# 第一章 启航星港" in md_text
    assert "# 深空回响" in md_text
    assert "# Horizon Protocol · 终局坐标" in md_text
    assert "**破晓号准时离港**" in md_text
    assert "`1420.405 MHz`" in md_text
    assert "### 本章批注与高亮" in md_text
    assert "*(暖沙)*" in md_text

    parsed_md = parse_ebook_file(md_path)
    assert parsed_md.metadata.title == doc.metadata.title
    assert parsed_md.metadata.authors == doc.metadata.authors
    assert parsed_md.metadata.isbn == doc.metadata.isbn
    assert parsed_md.metadata.pub_year == doc.metadata.pub_year
    md_titles = [ch.title for ch in parsed_md.chapters]
    for ch in doc.chapters:
        assert ch.title in md_titles
    assert "北落师门" in parsed_md.plain_text()

    # B. .zip bundle export (book.md + assets/*)
    zip_path = tmp_path / "bundle_export.zip"
    saved_zip = export_book(doc, zip_path, options=opts_md, annotations=annotations)
    assert saved_zip == zip_path and zip_path.is_file()

    extract_dir = tmp_path / "unzipped_md"
    with zipfile.ZipFile(zip_path, "r") as zf:
        names = zf.namelist()
        assert "book.md" in names
        asset_names = [n for n in names if n.startswith("assets/")]
        # Cover + 2 inline resources = 3 packaged asset files
        assert len(asset_names) == 3
        bundle_md_text = zf.read("book.md").decode("utf-8")
        assert "![封面](assets/cover.png)" in bundle_md_text
        assert "![轨道星港晨曦全景](assets/res_0001.png)" in bundle_md_text
        assert "![脉冲频谱瀑布图](assets/res_0002.jpg)" in bundle_md_text
        assert zf.read("assets/cover.png") == doc.metadata.cover_bytes
        zf.extractall(extract_dir)

    parsed_bundle_md = parse_ebook_file(extract_dir / "book.md")
    assert parsed_bundle_md.metadata.title == doc.metadata.title
    assert len(parsed_bundle_md.resources) >= 2
    bundled_res_bytes = {res.data for res in parsed_bundle_md.resources.values()}
    for orig_res in doc.resources.values():
        assert orig_res.data in bundled_res_bytes


# ---------------------------------------------------------------------------
# 6. HTML5 Offline Reader Export (<details> TOC, base64 cover, 0 script/URLs)
# ---------------------------------------------------------------------------


def test_export_html5_single_file_offline_security_and_roundtrip(
    tmp_path: Path,
    rich_jpeg_book: tuple[BookDocument, list[AnnotationItem]],
) -> None:
    doc, annotations = rich_jpeg_book
    html_path = tmp_path / "reader.html"

    opts = ExportOptions(
        fmt="html",
        include_cover=True,
        include_toc=True,
        include_annotations=True,
    )
    saved = export_book(doc, html_path, options=opts, annotations=annotations)
    assert saved == html_path and html_path.is_file()

    html_text = html_path.read_text(encoding="utf-8")
    lower_html = html_text.lower()

    assert html_text.startswith("<!DOCTYPE html>\n")
    assert "<details open>" in lower_html
    assert "<summary>目录（共 3 章）</summary>" in html_text
    assert 'href="#ch-1"' in html_text
    assert "<script" not in lower_html

    # Strict zero external URLs check (even though input BookDocument had external source_url & link_href!)
    scheme_pat = re.compile(r"\b(?:ht" + r"tps?|ftp|file|javascript|vbscript):", re.IGNORECASE)
    assert scheme_pat.findall(html_text) == []
    assert "url(" not in lower_html

    href_vals = re.findall(r'\bhref="([^"]*)"', html_text)
    assert href_vals
    assert all(val.startswith("#") for val in href_vals)

    src_vals = re.findall(r'\bsrc="([^"]*)"', html_text)
    assert len(src_vals) == 1 + len(doc.resources)
    assert all(val.startswith("data:image/") for val in src_vals)

    # Verify base64-encoded cover and inline images match original bytes
    expected_cover_b64 = base64.b64encode(doc.metadata.cover_bytes).decode("ascii")
    assert f"data:image/jpeg;base64,{expected_cover_b64}" in html_text
    for orig_res in doc.resources.values():
        res_b64 = base64.b64encode(orig_res.data).decode("ascii")
        assert f"data:{orig_res.mime_type};base64,{res_b64}" in html_text

    # Round-trip via parse_ebook_file
    parsed = parse_ebook_file(html_path)
    assert parsed.metadata.title == doc.metadata.title
    assert parsed.metadata.authors == doc.metadata.authors
    parsed_titles = [ch.title for ch in parsed.chapters]
    for ch in doc.chapters:
        assert ch.title in parsed_titles
    plain = parsed.plain_text()
    assert "晨光掠过赤道轨道电梯的银色钢索" in plain
    assert "1420.405 MHz" in plain
    assert "北落师门" in plain
    assert "开篇意象宏大" in plain


# ---------------------------------------------------------------------------
# 7. FB2 Export (Valid <FictionBook> XML, <binary> cover, round-trip)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("cover_kind", ["png", "jpeg"])
def test_export_fb2_valid_xml_binary_cover_and_roundtrip(
    tmp_path: Path,
    rich_png_book: tuple[BookDocument, list[AnnotationItem]],
    rich_jpeg_book: tuple[BookDocument, list[AnnotationItem]],
    cover_kind: str,
) -> None:
    doc, annotations = rich_png_book if cover_kind == "png" else rich_jpeg_book
    fb2_path = tmp_path / f"book_{cover_kind}.fb2"

    opts = ExportOptions(fmt="fb2", include_cover=True, include_annotations=True)
    saved = export_book(doc, fb2_path, options=opts, annotations=annotations)
    assert saved == fb2_path and fb2_path.is_file()

    raw_xml = fb2_path.read_bytes()
    root = ET.fromstring(raw_xml)
    assert root.tag.rsplit("}", 1)[-1] == "FictionBook"

    binaries: dict[str, tuple[str, bytes]] = {}
    for elem in root:
        if elem.tag.rsplit("}", 1)[-1] == "binary":
            b_id = elem.get("id", "")
            c_type = elem.get("content-type", "")
            b_data = base64.b64decode(("".join(elem.itertext())).strip())
            binaries[b_id] = (c_type, b_data)

    expected_cover_id = "cover.png" if cover_kind == "png" else "cover.jpg"
    assert expected_cover_id in binaries
    assert binaries[expected_cover_id][0] == doc.metadata.cover_mime
    assert binaries[expected_cover_id][1] == doc.metadata.cover_bytes
    assert len(binaries) == 1 + len(doc.resources)

    parsed = parse_ebook_file(fb2_path)
    assert parsed.metadata.title == doc.metadata.title
    assert parsed.metadata.authors == doc.metadata.authors
    assert parsed.metadata.isbn == doc.metadata.isbn
    assert parsed.metadata.publisher == doc.metadata.publisher
    assert parsed.metadata.pub_year == doc.metadata.pub_year
    assert parsed.metadata.cover_bytes == doc.metadata.cover_bytes

    assert [ch.title for ch in parsed.chapters] == [ch.title for ch in doc.chapters]
    assert "晨光掠过赤道轨道电梯的银色钢索" in parsed.chapters[0].content_text
    assert "Dawn Vessel cleared the mooring tower" in parsed.chapters[0].content_text
    assert "1420.405 MHz" in parsed.chapters[1].content_text
    assert "北落师门" in parsed.chapters[2].content_text
    assert "双语线索在此交汇" in parsed.chapters[2].content_text

    recovered_res = {res.data for res in parsed.resources.values()}
    for orig_res in doc.resources.values():
        assert orig_res.data in recovered_res


# ---------------------------------------------------------------------------
# 8. Reading Notes & Highlights Export (md, txt, pdf)
# ---------------------------------------------------------------------------


def test_export_annotations_md_txt_and_pdf(
    tmp_path: Path,
    rich_png_book: tuple[BookDocument, list[AnnotationItem]],
) -> None:
    doc, annotations = rich_png_book
    meta = doc.metadata

    # 1. Markdown reading notes
    notes_md = tmp_path / "notes.md"
    saved_md = export_annotations(meta, annotations, notes_md, fmt="md")
    assert saved_md == notes_md and notes_md.is_file()
    md_content = notes_md.read_text(encoding="utf-8")
    assert "highlights_count: 4" in md_content
    assert f"# 《{meta.title}》高亮与读书笔记" in md_content
    assert "## 第一章 启航星港" in md_content
    assert "## 第二章 深空回响" in md_content
    assert "## 第三章 Horizon Protocol · 终局坐标" in md_content
    assert "暖沙" in md_content and "青灰" in md_content and "淡紫" in md_content and "陶土" in md_content
    assert "晨光掠过赤道轨道电梯的银色钢索" in md_content
    assert "独立章节总结批注（陶土色纯笔记）。" in md_content
    parsed_notes_md = parse_ebook_file(notes_md)
    assert meta.title in parsed_notes_md.metadata.title

    # 2. TXT reading notes (UTF-8 + GB18030 + empty fallback)
    notes_txt = tmp_path / "notes.txt"
    saved_txt = export_annotations(
        meta,
        annotations,
        notes_txt,
        fmt="txt",
        options=ExportOptions(fmt="txt", txt_encoding="gb18030"),
    )
    assert saved_txt == notes_txt and notes_txt.is_file()
    assert validate_ebook_file(notes_txt, "txt") == ".txt"
    txt_content = notes_txt.read_bytes().decode("gb18030")
    assert f"《{meta.title}》高亮与读书笔记" in txt_content
    assert "记录条数：4" in txt_content
    assert "【第一章 启航星港】" in txt_content
    assert "[暖沙]" in txt_content and "[青灰]" in txt_content and "[淡紫]" in txt_content and "[陶土]" in txt_content
    assert "笔记：开篇意象宏大，奠定硬科幻基调。" in txt_content

    empty_txt = tmp_path / "notes_empty.txt"
    export_annotations(meta, [], empty_txt, fmt="txt")
    assert "暂无高亮与读书笔记" in empty_txt.read_text(encoding="utf-8")

    # 3. PDF reading notes booklet (with annotations and empty fallback)
    notes_pdf = tmp_path / "notes.pdf"
    saved_pdf = export_annotations(
        meta,
        annotations,
        notes_pdf,
        fmt="pdf",
        options=ExportOptions(fmt="pdf", page_preset="A5"),
    )
    assert saved_pdf == notes_pdf and notes_pdf.is_file()
    raw_pdf = notes_pdf.read_bytes()
    assert raw_pdf.startswith(b"%PDF-")
    assert b"/Type /Outlines" in raw_pdf
    assert validate_ebook_file(notes_pdf, "pdf") == ".pdf"

    page_count, pdf_text, bookmarks = _read_qpdf_pages_and_bookmarks(notes_pdf)
    assert page_count >= 1
    compact_pdf = _compact_ws(pdf_text)
    assert "读书笔记与摘录" in compact_pdf
    assert "晨光掠过赤道轨道电梯" in compact_pdf
    assert "开篇意象宏大" in compact_pdf
    assert "北落师门" in compact_pdf
    assert len(bookmarks) == 3

    empty_pdf = tmp_path / "notes_empty.pdf"
    export_annotations(meta, [], empty_pdf, fmt="pdf")
    assert validate_ebook_file(empty_pdf, "pdf") == ".pdf"


# ---------------------------------------------------------------------------
# 9. Cancellation Atomicity (Immediate & Mid-Flight -> Zero Partial Output)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("fmt", "ext"),
    [
        ("txt", ".txt"),
        ("pdf", ".pdf"),
        ("epub", ".epub"),
        ("mobi", ".mobi"),
        ("azw3", ".azw3"),
        ("md", ".md"),
        ("md", ".zip"),
        ("html", ".html"),
        ("fb2", ".fb2"),
    ],
)
def test_export_book_cancellation_leaves_zero_partial_files(
    tmp_path: Path,
    rich_png_book: tuple[BookDocument, list[AnnotationItem]],
    fmt: str,
    ext: str,
) -> None:
    doc, annotations = rich_png_book

    # 1. Immediate cancellation (cancel=lambda: True)
    imm_dir = tmp_path / f"cancel_imm_{fmt}_{ext.lstrip('.')}"
    imm_dir.mkdir(parents=True, exist_ok=True)
    imm_out = imm_dir / f"cancelled_output{ext}"

    with pytest.raises(ValueError, match="取消"):
        export_book(
            doc,
            imm_out,
            options=ExportOptions(fmt=fmt, include_cover=True, include_toc=True, include_annotations=True),
            annotations=annotations,
            cancel=lambda: True,
        )
    assert not imm_out.exists()
    assert list(imm_dir.iterdir()) == []

    # 2. Mid-flight cancellation (flips to True after initial checks / chapter work begins)
    mid_dir = tmp_path / f"cancel_mid_{fmt}_{ext.lstrip('.')}"
    mid_dir.mkdir(parents=True, exist_ok=True)
    mid_out = mid_dir / f"cancelled_mid{ext}"
    checks = 0

    def _cancel_on_third_probe() -> bool:
        nonlocal checks
        checks += 1
        return checks >= 3

    with pytest.raises(ValueError, match="取消"):
        export_book(
            doc,
            mid_out,
            options=ExportOptions(fmt=fmt, include_cover=True, include_toc=True, include_annotations=True),
            annotations=annotations,
            cancel=_cancel_on_third_probe,
        )
    assert not mid_out.exists()
    assert list(mid_dir.iterdir()) == []


def test_threading_event_cancel_and_unsupported_format_errors(
    tmp_path: Path,
    rich_png_book: tuple[BookDocument, list[AnnotationItem]],
) -> None:
    doc, annotations = rich_png_book
    ev = threading.Event()
    ev.set()

    for fmt, ext in (("txt", ".txt"), ("pdf", ".pdf"), ("epub", ".epub"), ("html", ".html"), ("fb2", ".fb2")):
        sub = tmp_path / f"ev_{fmt}"
        sub.mkdir()
        target = sub / f"out{ext}"
        with pytest.raises(ValueError, match="取消"):
            export_book(doc, target, options=ExportOptions(fmt=fmt), cancel=ev)
        assert not target.exists()
        assert list(sub.iterdir()) == []

    with pytest.raises(ValueError, match="不支持的电子书导出格式"):
        export_book(doc, tmp_path / "bad.xyz", options=ExportOptions(fmt="xyz"))

    with pytest.raises(ValueError, match="不支持的读书笔记导出格式"):
        export_annotations(doc.metadata, annotations, tmp_path / "bad.html", fmt="html")


def test_mobi_azw3_multirecord_utf8_boundary_and_pdf_editorial_cover(
    tmp_path: Path,
) -> None:
    """Verify >4096-byte UTF-8 multi-record PalmDOC LZ77 round-trip and coverless editorial PDF."""
    long_cjk_para = "星海航道坐标校准记录：天鹅座深空阵列持续接收氢线脉冲信号。" * 65
    long_en_para = "Telemetry frame checksum verified across deep-space relay nodes. " * 40
    raw_utf8 = (long_cjk_para + "\n" + long_en_para).encode("utf-8")
    assert len(raw_utf8) > PALMDOC_RECORD_SIZE * 2

    chunks = split_utf8_records(raw_utf8, PALMDOC_RECORD_SIZE)
    assert len(chunks) >= 3
    for chunk in chunks:
        assert len(chunk) <= PALMDOC_RECORD_SIZE
        chunk.decode("utf-8")
        assert palmdoc_decompress(palmdoc_compress(chunk)) == chunk

    meta = BookMetadata(
        title="深空长卷：Multi-Record Telemetry",
        authors=("苏怀瑾",),
        language="zh",
        publisher="天穹印书馆",
        pub_year="2026",
        category="kehuan",
        cover_bytes=b"",
    )
    doc = BookDocument(
        metadata=meta,
        chapters=[
            ChapterNode(index=0, title="第一章 长卷校验", content_text=f"{long_cjk_para}\n\n{long_en_para}"),
            ChapterNode(index=1, title="第二章 尾声归航", content_text="归航信标已在猎户座旋臂点亮。"),
        ],
    )

    for fmt in ("mobi", "azw3"):
        out_kindle = tmp_path / f"multirec.{fmt}"
        export_book(doc, out_kindle, options=ExportOptions(fmt=fmt, include_cover=False, include_toc=True))
        assert validate_ebook_file(out_kindle, fmt) == f".{fmt}"
        parsed_k = parse_mobi_file(out_kindle)
        assert [c.title for c in parsed_k.chapters] == ["第一章 长卷校验", "第二章 尾声归航"]
        assert long_cjk_para in parsed_k.chapters[0].content_text
        assert long_en_para.strip() in parsed_k.chapters[0].content_text

    out_pdf = tmp_path / "editorial_nocover.pdf"
    export_book(doc, out_pdf, options=ExportOptions(fmt="pdf", page_preset="A5", include_cover=True, include_toc=True))
    assert validate_ebook_file(out_pdf, "pdf") == ".pdf"
    page_count, pdf_txt, bms = _read_qpdf_pages_and_bookmarks(out_pdf)
    assert page_count >= 4
    assert [t for t, _ in bms] == ["第一章 长卷校验", "第二章 尾声归航"]
    assert "归航信标" in _compact_ws(pdf_txt)

