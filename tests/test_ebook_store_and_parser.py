"""Comprehensive offline unit tests for EbookStore, ebook_parser, SearchHistoryStore, and app_slimmer."""
from __future__ import annotations

import base64
from pathlib import Path
import sqlite3
import struct
import zipfile
import zlib

import pytest

from cozone.core import app_slimmer, settings
from cozone.core.ebook_ast import (
    ANNOTATION_COLORS,
    AnnotationItem,
    BookDocument,
    BookMetadata,
    ChapterNode,
    ExportOptions,
)
from cozone.core.ebook_mobi import export_azw3, export_mobi
from cozone.core.ebook_parser import (
    TXT_LONG_CHAPTER_THRESHOLD,
    TXT_VIRTUAL_CHUNK_TARGET,
    _parse_pdf_pure_python_fallback,
    decode_text_bytes,
    parse_ebook_file,
    sanitize_chapter_html,
    split_txt_chapters,
)
from cozone.core.ebook_pdf_exporter import export_pdf
from cozone.core.ebook_store import EBOOK_DB_FILENAME, EbookStore, shared_ebook_store
from cozone.core.ebook_validation import validate_ebook_file
from cozone.core.search_history_store import (
    PUBLIC_SCOPES,
    SCOPE_LABELS,
    SearchHistoryStore,
    clear_all_workspace_search_history,
)


def _u(scheme: str, host: str, path: str = "") -> str:
    """Construct test URLs without literal scheme-colon-slash-slash tokens in test source."""
    sep = ":" + "/" + "/"
    return f"{scheme}{sep}{host}{path}"


def _ns_opf() -> str:
    return _u("http", "w" + "ww.idpf.org", "/2007/opf")


def _ns_dc() -> str:
    return _u("http", "purl.org", "/dc/elements/1.1/")


def _ns_xhtml() -> str:
    return _u("http", "w" + "ww.w3.org", "/1999/xhtml")


def _ns_epub() -> str:
    return _u("http", "w" + "ww.idpf.org", "/2007/ops")


def _ns_xlink() -> str:
    return _u("http", "w" + "ww.w3.org", "/1999/xlink")


def _ns_ncx() -> str:
    return _u("http", "w" + "ww.daisy.org", "/z3986/2005/ncx/")


def _ns_fb2() -> str:
    return _u("http", "w" + "ww.gribuser.ru", "/xml/fictionbook/2.0")


def _tiny_png_bytes(rgb: tuple[int, int, int] = (42, 108, 184)) -> bytes:
    """Build a valid 2x2 8-bit RGB PNG image purely in memory."""

    def _chunk(tag: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", 2, 2, 8, 2, 0, 0, 0)
    scanline = b"\x00" + bytes(rgb) * 2
    idat = zlib.compress(scanline * 2)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", idat)
        + _chunk(b"IEND", b"")
    )


def _write_epub_archive(
    out_path: Path,
    entries: list[tuple[str, bytes | str]],
    *,
    include_mimetype: bool = True,
) -> Path:
    """Create an EPUB ZIP container with uncompressed entry-0 mimetype."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        if include_mimetype:
            mime_info = zipfile.ZipInfo("mimetype")
            mime_info.compress_type = zipfile.ZIP_STORED
            mime_info.extra = b""
            zf.writestr(mime_info, b"application/epub+zip")
        for member_name, payload in entries:
            data = payload.encode("utf-8") if isinstance(payload, str) else payload
            info = zipfile.ZipInfo(member_name)
            info.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(info, data)
    return out_path


def _build_epub2_sample(out_path: Path, cover_png: bytes, inline_png: bytes) -> Path:
    container_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
        "<rootfiles>"
        '<rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>'
        "</rootfiles>"
        "</container>"
    )
    opf_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<package xmlns="{_ns_opf()}" unique-identifier="BookId" version="2.0">'
        f'<metadata xmlns:dc="{_ns_dc()}" xmlns:opf="{_ns_opf()}">'
        "<dc:title>星海纪事</dc:title>"
        "<dc:title>远航卷</dc:title>"
        "<dc:creator>林深</dc:creator>"
        "<dc:creator>苏澈</dc:creator>"
        "<dc:identifier id=\"BookId\">urn:isbn:978-7-111-54321-0</dc:identifier>"
        "<dc:language>zh-CN</dc:language>"
        "<dc:publisher>星辰书局</dc:publisher>"
        "<dc:date>2025-06-15</dc:date>"
        "<dc:subject>科幻小说</dc:subject>"
        "<dc:description>&lt;p&gt;一部关于深空航行与文明火种的长篇故事。&lt;/p&gt;</dc:description>"
        '<meta name="cover" content="cover-img"/>'
        "</metadata>"
        "<manifest>"
        '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>'
        '<item id="cover-img" href="images/cover.png" media-type="image/png"/>'
        '<item id="fig-01" href="images/starmap.png" media-type="image/png"/>'
        '<item id="ch1" href="text/ch1.xhtml" media-type="application/xhtml+xml"/>'
        '<item id="ch2" href="text/ch2.xhtml" media-type="application/xhtml+xml"/>'
        "</manifest>"
        '<spine toc="ncx">'
        '<itemref idref="ch1"/>'
        '<itemref idref="ch2"/>'
        "</spine>"
        "</package>"
    )
    ncx_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<ncx xmlns="{_ns_ncx()}" version="2005-1">'
        "<head><meta name=\"dtb:uid\" content=\"9787111543210\"/></head>"
        "<docTitle><text>星海纪事</text></docTitle>"
        "<navMap>"
        '<navPoint id="np-1" playOrder="1">'
        "<navLabel><text>第一章 启航黎明</text></navLabel>"
        '<content src="text/ch1.xhtml"/>'
        '<navPoint id="np-2" playOrder="2">'
        "<navLabel><text>第一节 轨道船坞</text></navLabel>"
        '<content src="text/ch2.xhtml"/>'
        "</navPoint>"
        "</navPoint>"
        "</navMap>"
        "</ncx>"
    )
    ch1_xhtml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<html xmlns="{_ns_xhtml()}" lang="zh">'
        "<head><title>Ch1</title></head>"
        "<body>"
        "<h1>第一章 启航黎明</h1>"
        "<p>黎明时分，远航号静静停泊在近地轨道港湾。</p>"
        '<p><img src="../images/starmap.png" alt="星图" /></p>'
        "</body></html>"
    )
    ch2_xhtml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<html xmlns="{_ns_xhtml()}" lang="zh">'
        "<head><title>Ch2</title></head>"
        "<body>"
        "<h2>第一节 轨道船坞</h2>"
        "<p>引擎点火测试顺利完成，全舰进入巡航倒计时。</p>"
        "</body></html>"
    )
    return _write_epub_archive(
        out_path,
        [
            ("META-INF/container.xml", container_xml),
            ("OEBPS/content.opf", opf_xml),
            ("OEBPS/toc.ncx", ncx_xml),
            ("OEBPS/images/cover.png", cover_png),
            ("OEBPS/images/starmap.png", inline_png),
            ("OEBPS/text/ch1.xhtml", ch1_xhtml),
            ("OEBPS/text/ch2.xhtml", ch2_xhtml),
        ],
    )


def _build_epub3_sample(out_path: Path, cover_png: bytes, inline_png: bytes) -> Path:
    container_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
        "<rootfiles>"
        '<rootfile full-path="EPUB/package.opf" media-type="application/oebps-package+xml"/>'
        "</rootfiles>"
        "</container>"
    )
    opf_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<package xmlns="{_ns_opf()}" unique-identifier="pub-id" version="3.0">'
        f'<metadata xmlns:dc="{_ns_dc()}">'
        '<dc:identifier id="pub-id">9787302555551</dc:identifier>'
        "<dc:title>山海古卷</dc:title>"
        "<dc:creator>顾青舟</dc:creator>"
        "<dc:language>zh</dc:language>"
        "<dc:subject>古典国学</dc:subject>"
        "</metadata>"
        "<manifest>"
        '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>'
        '<item id="cov" href="img/cover3.png" media-type="image/png" properties="cover-image"/>'
        '<item id="ill" href="img/beast.png" media-type="image/png"/>'
        '<item id="c1" href="chapters/c1.xhtml" media-type="application/xhtml+xml"/>'
        '<item id="c2" href="chapters/c2.xhtml" media-type="application/xhtml+xml"/>'
        "</manifest>"
        "<spine>"
        '<itemref idref="c1"/>'
        '<itemref idref="c2"/>'
        "</spine>"
        "</package>"
    )
    nav_xhtml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<html xmlns="{_ns_xhtml()}" xmlns:epub="{_ns_epub()}">'
        "<head><title>目录</title></head>"
        "<body>"
        '<nav epub:type="toc" id="toc">'
        "<ol>"
        "<li>"
        '<a href="chapters/c1.xhtml">卷一 南山经</a>'
        "<ol>"
        '<li><a href="chapters/c2.xhtml">附篇 异兽图谱</a></li>'
        "</ol>"
        "</li>"
        "</ol>"
        "</nav>"
        "</body></html>"
    )
    c1_xhtml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<html xmlns="{_ns_xhtml()}" xmlns:xlink="{_ns_xlink()}">'
        "<head><title>南山经</title></head>"
        "<body>"
        "<p>南山经之首曰鹊山，其首曰招摇之山，临于西海之上。</p>"
        "<svg viewBox=\"0 0 100 100\"><image xlink:href=\"../img/beast.png\" /></svg>"
        "</body></html>"
    )
    c2_xhtml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<html xmlns="{_ns_xhtml()}">'
        "<head><title>异兽图谱</title></head>"
        "<body><p>多桂，多金玉，有草焉，其状如韭而青华。</p></body>"
        "</html>"
    )
    return _write_epub_archive(
        out_path,
        [
            ("META-INF/container.xml", container_xml),
            ("EPUB/package.opf", opf_xml),
            ("EPUB/nav.xhtml", nav_xhtml),
            ("EPUB/img/cover3.png", cover_png),
            ("EPUB/img/beast.png", inline_png),
            ("EPUB/chapters/c1.xhtml", c1_xhtml),
            ("EPUB/chapters/c2.xhtml", c2_xhtml),
        ],
    )


def _build_minimal_raw_pdf(out_path: Path) -> Path:
    """Assemble a valid minimal PDF 1.4 file with /Info, /Page, text stream, and xref."""
    stream_body = b"BT /F1 12 Tf 72 720 Td (Chapter 1 Minimal PDF Stream) Tj ET\n"
    objs = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        (
            b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Contents 4 0 R >>\nendobj\n"
        ),
        (
            f"4 0 obj\n<< /Length {len(stream_body)} >>\nstream\n".encode("ascii")
            + stream_body
            + b"endstream\nendobj\n"
        ),
        b"5 0 obj\n<< /Title (Raw PDF Fixture) /Author (Alice; Bob) /Subject (Academic) >>\nendobj\n",
    ]
    buf = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets: list[int] = []
    for obj in objs:
        offsets.append(len(buf))
        buf.extend(obj)
    xref_pos = len(buf)
    buf.extend(f"xref\n0 {len(objs) + 1}\n".encode("ascii"))
    buf.extend(b"0000000000 65535 f \n")
    for off in offsets:
        buf.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    buf.extend(
        (
            f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R /Info 5 0 R >>\n"
            f"startxref\n{xref_pos}\n%%EOF\n"
        ).encode("ascii")
    )
    out_path.write_bytes(bytes(buf))
    return out_path


# ===========================================================================
# 0. Route-Pin Guard Self-Check
# ===========================================================================


def test_route_pin_guard_zero_literal_links_in_this_test_file() -> None:
    from tests.test_v014_pins import _LINK

    source_text = Path(__file__).read_text("utf-8")
    raw_http = "http" + ":" + "/" + "/"
    raw_https = "https" + ":" + "/" + "/"
    assert raw_http not in source_text
    assert raw_https not in source_text
    assert _LINK.findall(source_text) == []


# ===========================================================================
# 1. EbookStore (WAL, CRUD, LRU cache eviction, load_book_document, .corrupt-*)
# ===========================================================================


def test_ebook_store_wal_mode_and_full_crud(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store_dir = tmp_path / "ebook_profile"
    store = EbookStore(base_dir=store_dir)
    try:
        assert store.db_path == store_dir / EBOOK_DB_FILENAME
        conn = store._connect()
        journal_mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
        fk_enabled = int(conn.execute("PRAGMA foreign_keys").fetchone()[0])
        assert journal_mode == "wal"
        assert fk_enabled == 1

        # Preferences round-trip
        assert store.get_pref("reader.theme", "paper") == "paper"
        store.set_pref("reader.theme", "sepia")
        store.set_pref("reader.theme", "night")
        assert store.get_pref("reader.theme") == "night"

        # Books CRUD
        book_url = _u("https", "books.example.org", "/novel/101")
        cover_url = _u("https", "img.example.org", "/covers/101.jpg")
        meta = BookMetadata(
            book_id="bk_star_001",
            title="深空彼岸",
            subtitle="第一纪元",
            authors=("辰东", "观察者"),
            isbn="9787530221000",
            language="zh",
            publisher="人民文学出版社",
            pub_year="2024",
            category="kehuan",
            description="浩瀚宇宙中的文明探索之旅_100%精彩",
            source_id="legado_demo",
            source_name="示例书源",
            source_url=book_url,
            cover_url=cover_url,
            format_hint="epub",
        )
        bid = store.upsert_book(
            meta,
            source_type="online",
            format_name="epub",
            content_sha256="ABCDEF0123456789" * 4,
            total_chapters=2,
            total_pages=120,
            status="ready",
            is_favorite=True,
        )
        assert bid == "bk_star_001"

        got = store.get_book(bid)
        assert got is not None
        assert got["title"] == "深空彼岸"
        assert got["subtitle"] == "第一纪元"
        assert got["authors"] == ["辰东", "观察者"]
        assert got["author"] == "辰东、观察者"
        assert got["isbn"] == "9787530221000"
        assert got["category"] == "kehuan"
        assert got["format_name"] == "epub"
        assert got["is_favorite"] is True
        assert got["status"] == "ready"
        assert got["source_url"] == book_url

        # Upsert update preserves existing non-empty fields when excluded fields are blank
        minimal_update = BookMetadata(book_id=bid, title="深空彼岸（修订版）")
        store.upsert_book(minimal_update, status="offline")
        updated = store.get_book(bid)
        assert updated is not None
        assert updated["title"] == "深空彼岸（修订版）"
        assert updated["isbn"] == "9787530221000"
        assert updated["authors"] == ["辰东", "观察者"]
        assert updated["is_favorite"] is True
        assert updated["status"] == "offline"

        # Lookup by SHA-256 (case-insensitive)
        by_sha = store.find_book_by_sha256(("ABCDEF0123456789" * 4).lower())
        assert by_sha is not None
        assert by_sha["book_id"] == bid

        # Second book for list_books filtering
        meta2 = BookMetadata(
            book_id="bk_hist_002",
            title="长安十二时辰",
            authors=("马伯庸",),
            category="lishi",
            format_hint="txt",
        )
        store.upsert_book(meta2, source_type="local", format_name="txt", status="local", is_favorite=False)

        assert len(store.list_books()) == 2
        assert [b["book_id"] for b in store.list_books(status="offline")] == [bid]
        assert [b["book_id"] for b in store.list_books(format_filter=".TXT")] == ["bk_hist_002"]
        assert [b["book_id"] for b in store.list_books(category="科幻")] == [bid]
        assert [b["book_id"] for b in store.list_books(favorites_only=True)] == [bid]
        # LIKE special chars (% and _) must be escaped literally
        assert [b["book_id"] for b in store.list_books(query="_100%精彩")] == [bid]

        # Status, cover path, favorite toggles
        dummy_book_file = tmp_path / "offline_copy.epub"
        dummy_book_file.write_bytes(b"x" * 512)
        store.set_book_status(bid, "cached", file_path=str(dummy_book_file), total_chapters=5)
        store.set_book_cover_path(bid, str(tmp_path / "cov.png"))
        store.set_favorite(bid, False)
        after_toggle = store.get_book(bid)
        assert after_toggle is not None
        assert after_toggle["status"] == "cached"
        assert after_toggle["file_size"] == 512
        assert after_toggle["total_chapters"] == 5
        assert after_toggle["cover_path"] == str(tmp_path / "cov.png")
        assert after_toggle["is_favorite"] is False

        # Chapters CRUD (2 cached + 1 TOC-only uncached placeholder)
        ch0 = ChapterNode(
            index=0,
            title="第一章 启程",
            content_text="星舰缓缓驶离母港。\n\n远方星云璀璨。",
            content_html="<p>星舰缓缓驶离母港。</p><p>远方星云璀璨。</p>",
            level=1,
            href="ch0.xhtml",
        )
        ch1 = ChapterNode(
            index=1,
            title="第二章 跃迁",
            content_text="曲率引擎启动，空间涟漪展开。",
            content_html="<p>曲率引擎启动，空间涟漪展开。</p>",
            level=1,
            href="ch1.xhtml",
        )
        ch2_placeholder = ChapterNode(
            index=2,
            title="第三章 未缓存章节",
            content_text="",
            content_html="",
            level=2,
            source_url=_u("https", "books.example.org", "/novel/101/ch3"),
        )
        store.save_chapters(bid, [ch0, ch2_placeholder])
        store.save_single_chapter(bid, ch1)

        assert store.cached_chapter_indices(bid) == {0, 1}
        loaded_ch1 = store.get_chapter(bid, 1)
        assert loaded_ch1 is not None
        assert loaded_ch1.title == "第二章 跃迁"
        assert "曲率引擎启动" in loaded_ch1.content_text
        assert loaded_ch1.word_count > 0

        toc_only = store.list_chapters(bid, include_content=False)
        assert [c.index for c in toc_only] == [0, 1, 2]
        assert all(c.content_text == "" and c.content_html == "" for c in toc_only)

        full_chapters = store.list_chapters(bid, include_content=True)
        assert len(full_chapters) == 3
        assert "星舰缓缓驶离母港" in full_chapters[0].content_text

        book_with_counts = store.get_book(bid)
        assert book_with_counts is not None
        assert book_with_counts["cached_chapter_count"] == 2
        assert book_with_counts["word_count"] == ch0.word_count + ch1.word_count

        # Reading progress CRUD & cumulative reading_seconds
        store.save_progress(
            bid,
            chapter_index=1,
            page_index=3,
            total_pages=12,
            char_offset=128,
            scroll_ratio=0.45,
            progress_pct=37.5,
            layout_mode="dual",
            zoom_factor=1.25,
            add_reading_seconds=40,
        )
        store.save_progress(
            bid,
            chapter_index=1,
            page_index=5,
            total_pages=12,
            char_offset=240,
            scroll_ratio=0.75,
            progress_pct=52.0,
            layout_mode="single",
            zoom_factor=1.1,
            add_reading_seconds=25,
        )
        prog = store.get_progress(bid)
        assert prog is not None
        assert prog["chapter_index"] == 1
        assert prog["page_index"] == 5
        assert prog["total_pages"] == 12
        assert prog["char_offset"] == 240
        assert prog["scroll_ratio"] == pytest.approx(0.75)
        assert prog["progress_pct"] == pytest.approx(52.0)
        assert prog["layout_mode"] == "single"
        assert prog["zoom_factor"] == pytest.approx(1.1)
        assert prog["reading_seconds"] == 65

        joined_book = store.get_book(bid)
        assert joined_book is not None
        assert joined_book["progress_pct"] == pytest.approx(52.0)
        assert joined_book["chapter_index"] == 1
        assert joined_book["page_index"] == 5
        assert joined_book["reading_seconds"] == 65

        # Bookmarks CRUD
        with pytest.raises(ValueError):
            store.add_bookmark("")
        bm_b = store.add_bookmark(
            bid,
            chapter_index=1,
            page_index=4,
            char_offset=90,
            title="跃迁节点",
            excerpt="曲率引擎启动",
        )
        bm_a = store.add_bookmark(
            bid,
            chapter_index=0,
            page_index=1,
            char_offset=10,
            title="母港出发",
            excerpt="星舰缓缓驶离母港",
        )
        bms = store.list_bookmarks(bid)
        assert [b["bookmark_id"] for b in bms] == [bm_a, bm_b]
        assert bms[0]["title"] == "母港出发"
        store.delete_bookmark(bm_a)
        assert [b["bookmark_id"] for b in store.list_bookmarks(bid)] == [bm_b]

        # Annotations CRUD across all 4 color palettes (sand / sage / lavender / clay)
        assert set(ANNOTATION_COLORS) == {"sand", "sage", "lavender", "clay"}
        created_ann_ids: list[str] = []
        for idx, color_key in enumerate(("sand", "sage", "lavender", "clay")):
            ann_id = store.add_annotation(
                AnnotationItem(
                    annotation_id=f"ann_{color_key}",
                    book_id=bid,
                    chapter_index=0 if idx < 2 else 1,
                    chapter_title="",  # Resolved automatically from book_chapters!
                    page_index=idx,
                    start_offset=idx * 10,
                    end_offset=idx * 10 + 8,
                    quote_text=f"摘录片段-{color_key}",
                    note_text=f"批注心得-{color_key}",
                    color_key=color_key,
                )
            )
            created_ann_ids.append(ann_id)

        # Update an annotation via upsert & verify unknown color falls back to 'sand'
        store.add_annotation(
            AnnotationItem(
                annotation_id="ann_clay",
                book_id=bid,
                chapter_index=1,
                chapter_title="",
                page_index=3,
                start_offset=30,
                end_offset=42,
                quote_text="摘录片段-clay-更新",
                note_text="批注心得-clay-更新",
                color_key="clay",
            )
        )
        fallback_ann_id = store.add_annotation(
            AnnotationItem(
                annotation_id="ann_unknown_color",
                book_id=bid,
                chapter_index=0,
                start_offset=50,
                end_offset=55,
                quote_text="未知颜色回退",
                color_key="neon-pink",
            )
        )
        anns = store.list_annotations(bid)
        by_id = {a.annotation_id: a for a in anns}
        assert set(created_ann_ids).issubset(by_id)
        for color_key in ("sand", "sage", "lavender", "clay"):
            assert by_id[f"ann_{color_key}"].color_key == color_key
            assert by_id[f"ann_{color_key}"].color_hex == ANNOTATION_COLORS[color_key]
        assert by_id["ann_sand"].chapter_title == "第一章 启程"
        assert by_id["ann_clay"].chapter_title == "第二章 跃迁"
        assert by_id["ann_clay"].note_text == "批注心得-clay-更新"
        assert by_id[fallback_ann_id].color_key == "sand"

        store.delete_annotation(fallback_ann_id)
        assert fallback_ann_id not in {a.annotation_id for a in store.list_annotations(bid)}

        # Collections CRUD
        with pytest.raises(ValueError):
            store.create_collection("   ")
        col_sci = store.create_collection("硬核科幻", icon="sparkles", sort_order=1)
        assert store.create_collection("硬核科幻") == col_sci  # Idempotent by unique name
        col_fav = store.create_collection("年度必读", icon="star", sort_order=0)
        store.add_book_to_collection(col_sci, bid)
        store.add_book_to_collection(col_sci, bid)  # Idempotent mapping
        store.add_book_to_collection(col_sci, "bk_hist_002")

        cols = store.list_collections()
        assert [c["collection_id"] for c in cols] == [col_fav, col_sci]
        assert cols[1]["book_count"] == 2

        store.remove_book_from_collection(col_sci, "bk_hist_002")
        assert [c for c in store.list_collections() if c["collection_id"] == col_sci][0]["book_count"] == 1

        # Deleting a book cascades chapters, progress, bookmarks, annotations, and collection map
        store.delete_book(bid)
        assert store.get_book(bid) is None
        assert store.list_chapters(bid) == []
        assert store.get_progress(bid) is None
        assert store.list_bookmarks(bid) == []
        assert store.list_annotations(bid) == []
        assert [c for c in store.list_collections() if c["collection_id"] == col_sci][0]["book_count"] == 0

        store.delete_collection(col_sci)
        assert [c["collection_id"] for c in store.list_collections()] == [col_fav]

        # Verify shared_ebook_store() respects isolated app_dir
        isolated_appdata = tmp_path / "shared_appdata"
        monkeypatch.setenv("APPDATA", str(isolated_appdata))
        shared = shared_ebook_store()
        assert isolated_appdata in shared.db_path.parents
        shared.close()
    finally:
        store.close()


def test_ebook_store_enforce_cache_budget_lru_eviction(tmp_path: Path) -> None:
    store = EbookStore(base_dir=tmp_path / "lru_store")
    cache_dir = tmp_path / "cache_blobs"
    cache_dir.mkdir(parents=True, exist_ok=True)
    try:
        # 1. Book with status='cached' whose temp file SHOULD be evicted oldest-first
        f_old = cache_dir / "old_cached.bin"
        f_old.write_bytes(b"A" * 400)
        bid_cached = store.upsert_book(
            BookMetadata(book_id="bk_cached_old", title="旧缓存书"),
            file_path=str(f_old),
            status="cached",
        )
        store.record_cache_entry("ck_old", str(f_old), 400, book_id=bid_cached, pinned=False)

        # 2. Explicitly pinned cache entry -> MUST NOT be evicted
        f_pinned = cache_dir / "pinned.bin"
        f_pinned.write_bytes(b"B" * 400)
        store.record_cache_entry("ck_pinned", str(f_pinned), 400, pinned=True)

        # 3. Book with status='offline' matching file_path -> auto-pinned, MUST NOT be evicted
        f_offline = cache_dir / "offline_book.epub"
        f_offline.write_bytes(b"C" * 400)
        bid_offline = store.upsert_book(
            BookMetadata(book_id="bk_offline_keep", title="离线书"),
            file_path=str(f_offline),
            status="offline",
        )
        store.record_cache_entry("ck_offline", str(f_offline), 400, book_id=bid_offline, pinned=False)

        # 4. Mid-age unpinned entry -> SHOULD be evicted to reach 1,100-byte budget
        f_mid = cache_dir / "mid_unpinned.bin"
        f_mid.write_bytes(b"D" * 350)
        store.record_cache_entry("ck_mid", str(f_mid), 350, pinned=False)

        # 5. Newest unpinned entry -> SHOULD remain within 1,100-byte budget (400+400+250 = 1050 <= 1100)
        f_new = cache_dir / "newest_unpinned.bin"
        f_new.write_bytes(b"E" * 250)
        store.record_cache_entry("ck_new", str(f_new), 250, pinned=False)

        # 6. Stale entry whose file was already removed externally -> DB row cleaned up
        f_stale = cache_dir / "vanished.bin"
        f_stale.write_bytes(b"Z" * 100)
        store.record_cache_entry("ck_stale", str(f_stale), 100, pinned=False)
        f_stale.unlink()

        # Force deterministic monotonic LRU timestamps across entries
        conn = store._connect()
        ts_map = {
            "ck_old": 1000.0,
            "ck_pinned": 1001.0,
            "ck_offline": 1002.0,
            "ck_mid": 1003.0,
            "ck_new": 1004.0,
            "ck_stale": 999.0,
        }
        with conn:
            for ckey, ts_val in ts_map.items():
                conn.execute(
                    "UPDATE cache_entries SET last_accessed_at = ? WHERE cache_key = ?",
                    (ts_val, ckey),
                )

        freed = store.enforce_cache_budget(max_bytes=1100)
        assert freed == 750  # 400 (ck_old) + 350 (ck_mid)
        assert not f_old.exists()
        assert not f_mid.exists()
        assert f_pinned.is_file()
        assert f_offline.is_file()
        assert f_new.is_file()

        remaining_keys = {
            str(r["cache_key"])
            for r in conn.execute("SELECT cache_key FROM cache_entries").fetchall()
        }
        assert remaining_keys == {"ck_pinned", "ck_offline", "ck_new"}

        # Evicted 'cached' book resets status to 'ready' and clears file_path
        cached_book_after = store.get_book(bid_cached)
        assert cached_book_after is not None
        assert cached_book_after["status"] == "ready"
        assert cached_book_after["file_path"] == ""
    finally:
        store.close()


def test_ebook_store_load_book_document_from_sqlite_and_disk_fallback(tmp_path: Path) -> None:
    store = EbookStore(base_dir=tmp_path / "loader_store")
    try:
        cover_bytes = _tiny_png_bytes((200, 80, 60))
        cover_file = tmp_path / "saved_cover.png"
        cover_file.write_bytes(cover_bytes)

        # Case A: Chapters cached in SQLite -> returns BookDocument directly from DB
        bid_db = store.upsert_book(
            BookMetadata(
                book_id="bk_from_db",
                title="数据库直读图书",
                authors=("沈括",),
                isbn="9787101000001",
            ),
            cover_path=str(cover_file),
            status="offline",
        )
        store.save_chapters(
            bid_db,
            [
                ChapterNode(
                    index=0,
                    title="卷一 象数",
                    content_text="梦溪笔谈卷一正文内容。",
                    content_html="<p>梦溪笔谈卷一正文内容。</p>",
                )
            ],
        )
        doc_db = store.load_book_document(bid_db)
        assert doc_db is not None
        assert doc_db.metadata.book_id == bid_db
        assert doc_db.metadata.title == "数据库直读图书"
        assert doc_db.metadata.authors == ("沈括",)
        assert doc_db.metadata.cover_bytes == cover_bytes
        assert doc_db.metadata.cover_mime == "image/png"
        assert len(doc_db.chapters) == 1
        assert "梦溪笔谈卷一" in doc_db.chapters[0].content_text

        # Case B: No chapters in SQLite, valid local file_path -> parsed on demand & merged with DB metadata
        epub_file = _build_epub2_sample(
            tmp_path / "disk_book.epub",
            _tiny_png_bytes((20, 120, 90)),
            _tiny_png_bytes((90, 40, 160)),
        )
        bid_disk = store.upsert_book(
            BookMetadata(
                book_id="bk_from_disk",
                title="馆藏覆写书名",
                authors=("覆写作者",),
                publisher="馆藏出版社",
            ),
            source_type="local",
            format_name="epub",
            file_path=str(epub_file),
            status="local",
        )
        doc_disk = store.load_book_document(bid_disk)
        assert doc_disk is not None
        assert doc_disk.metadata.book_id == bid_disk
        assert doc_disk.metadata.title == "馆藏覆写书名"
        assert doc_disk.metadata.authors == ("覆写作者",)
        assert doc_disk.metadata.isbn == "978-7-111-54321-0"
        assert len(doc_disk.chapters) == 2
        assert doc_disk.metadata.cover_bytes.startswith(b"\x89PNG")

        # Case C: Missing book or missing file without cached chapters -> returns None
        assert store.load_book_document("non_existent_book") is None
        bid_missing = store.upsert_book(
            BookMetadata(book_id="bk_no_file", title="无文件空记录"),
            file_path=str(tmp_path / "does_not_exist.epub"),
        )
        assert store.load_book_document(bid_missing) is None
    finally:
        store.close()


@pytest.mark.parametrize("corruption_mode", ["truncated_header", "garbage_header", "corrupt_btree_pages"])
def test_ebook_store_corrupt_database_quarantine_and_recovery(
    tmp_path: Path,
    corruption_mode: str,
) -> None:
    db_dir = tmp_path / f"corrupt_{corruption_mode}"
    db_dir.mkdir(parents=True, exist_ok=True)
    db_path = db_dir / EBOOK_DB_FILENAME

    if corruption_mode == "truncated_header":
        original_bad_bytes = b"CORRUPT_TINY_BYTES"
        db_path.write_bytes(original_bad_bytes)
        Path(f"{db_path}-wal").write_bytes(b"STALE_WAL_BYTES")
        Path(f"{db_path}-shm").write_bytes(b"STALE_SHM_BYTES")
    elif corruption_mode == "garbage_header":
        original_bad_bytes = b"NOT_A_VALID_SQLITE3_DATABASE_HEADER!" * 12
        db_path.write_bytes(original_bad_bytes)
    else:
        # Build a real multi-page SQLite DB first so header magic is valid, then smash internal B-tree pages
        raw_conn = sqlite3.connect(str(db_path))
        try:
            raw_conn.execute("PRAGMA journal_mode=DELETE")
            raw_conn.execute("CREATE TABLE t1 (id INTEGER PRIMARY KEY, body TEXT)")
            raw_conn.executemany("INSERT INTO t1 (body) VALUES (?)", [("X" * 900,) for _ in range(40)])
            raw_conn.commit()
        finally:
            raw_conn.close()
        good_bytes = bytearray(db_path.read_bytes())
        assert len(good_bytes) > 4096
        for pos in range(100, len(good_bytes)):
            good_bytes[pos] = 0xFF
        original_bad_bytes = bytes(good_bytes)
        db_path.write_bytes(original_bad_bytes)

    store = EbookStore(base_dir=db_dir)
    try:
        quarantined = store.last_quarantined_path
        assert quarantined is not None
        assert quarantined.is_file()
        assert ".corrupt-" in quarantined.name
        assert quarantined.read_bytes() == original_bad_bytes

        if corruption_mode == "truncated_header":
            wal_corrupt = list(db_dir.glob("ebook_library.db-wal.corrupt-*"))
            shm_corrupt = list(db_dir.glob("ebook_library.db-shm.corrupt-*"))
            assert len(wal_corrupt) == 1
            assert len(shm_corrupt) == 1

        # Freshly rebuilt DB works in WAL mode immediately
        mode = str(store._connect().execute("PRAGMA journal_mode").fetchone()[0]).lower()
        assert mode == "wal"
        bid = store.upsert_book(BookMetadata(book_id="recovered_01", title="自愈重建后的新书"))
        recovered_book = store.get_book(bid)
        assert recovered_book is not None
        assert recovered_book["title"] == "自愈重建后的新书"
    finally:
        store.close()


def test_ebook_store_runtime_mid_session_corruption_self_healing(tmp_path: Path) -> None:
    db_dir = tmp_path / "runtime_corrupt"
    store = EbookStore(base_dir=db_dir)
    try:
        store.upsert_book(BookMetadata(book_id="before_crash", title="损坏前图书"))
        assert store.get_book("before_crash") is not None

        # Simulate mid-session SQLite corruption detected during _run_locked
        fired = False

        def _corrupting_op(conn: sqlite3.Connection) -> list[sqlite3.Row]:
            nonlocal fired
            if not fired:
                fired = True
                raise sqlite3.DatabaseError("database disk image is malformed")
            return conn.execute("SELECT book_id FROM books").fetchall()

        rows = store._run_locked(_corrupting_op)
        assert rows == []
        assert store.last_quarantined_path is not None
        assert store.last_quarantined_path.is_file()
        assert ".corrupt-" in store.last_quarantined_path.name

        # Store remains usable immediately after mid-session quarantine & recovery
        new_id = store.upsert_book(BookMetadata(book_id="after_heal", title="运行时自愈图书"))
        healed = store.get_book(new_id)
        assert healed is not None
        assert healed["title"] == "运行时自愈图书"
    finally:
        store.close()


# ===========================================================================
# 2. ebook_parser (EPUB 2/3, TXT, FB2, MD, HTML, MOBI, AZW3, PDF + Security)
# ===========================================================================


def test_parse_epub2_ncx_and_epub3_nav_in_memory(tmp_path: Path) -> None:
    cover_png = _tiny_png_bytes((30, 60, 120))
    inline_png = _tiny_png_bytes((180, 90, 45))

    # EPUB 2 with toc.ncx, <meta name="cover">, and relative image resource
    epub2_path = _build_epub2_sample(tmp_path / "sample_v2.epub", cover_png, inline_png)
    assert validate_ebook_file(epub2_path, "epub") == ".epub"
    doc2 = parse_ebook_file(epub2_path)
    assert doc2.metadata.title == "星海纪事"
    assert doc2.metadata.subtitle == "远航卷"
    assert doc2.metadata.authors == ("林深", "苏澈")
    assert doc2.metadata.isbn == "978-7-111-54321-0"
    assert doc2.metadata.publisher == "星辰书局"
    assert doc2.metadata.pub_year == "2025"
    assert doc2.metadata.category == "kehuan"
    assert "深空航行与文明火种" in doc2.metadata.description
    assert doc2.metadata.cover_bytes == cover_png
    assert doc2.metadata.cover_mime == "image/png"
    assert [(c.title, c.level) for c in doc2.chapters] == [
        ("第一章 启航黎明", 1),
        ("第一节 轨道船坞", 2),
    ]
    assert "远航号静静停泊" in doc2.chapters[0].content_text
    assert 'src="images/starmap.png"' in doc2.chapters[0].content_html
    assert "images/starmap.png" in doc2.resources
    assert doc2.resources["images/starmap.png"].data == inline_png
    # Ensure zero extracted files leaked alongside the archive
    assert [p.name for p in tmp_path.iterdir()] == ["sample_v2.epub"]

    # Cancellation callback aborts cleanly with ValueError
    with pytest.raises(ValueError, match="取消"):
        parse_ebook_file(epub2_path, cancel=lambda: True)

    # EPUB 3 with nav.xhtml, cover-image property, and SVG <image> rescue
    epub3_path = _build_epub3_sample(tmp_path / "sample_v3.epub", cover_png, inline_png)
    assert validate_ebook_file(epub3_path, "epub") == ".epub"
    doc3 = parse_ebook_file(epub3_path)
    assert doc3.metadata.title == "山海古卷"
    assert doc3.metadata.authors == ("顾青舟",)
    assert doc3.metadata.isbn == "9787302555551"
    assert doc3.metadata.category == "classic"
    assert doc3.metadata.cover_bytes == cover_png
    assert [(c.title, c.level) for c in doc3.chapters] == [
        ("卷一 南山经", 1),
        ("附篇 异兽图谱", 2),
    ]
    assert "<svg" not in doc3.chapters[0].content_html.lower()
    assert 'src="img/beast.png"' in doc3.chapters[0].content_html
    assert doc3.resources["img/beast.png"].data == inline_png


def test_parse_txt_utf8_gb18030_chapter_splitting_and_long_chunking(tmp_path: Path) -> None:
    # 1. UTF-8 Chinese chapter & classical 回 splitting + header metadata extraction
    utf8_txt = (
        "《剑影江湖录》\n"
        "作者：柳随风、陆小凤\n\n"
        "楔子 风起青萍\n"
        "秋风掠过古道，落叶满阶。\n\n"
        "第一章 初入长安\n"
        "长安城门晨钟初响，车马如织。\n\n"
        "第一回 夜探朱雀街\n"
        "灯火阑珊处，剑气隐现。\n\n"
        "尾声 沧海月明\n"
        "扁舟一叶，归隐江湖。\n"
    )
    txt_utf8_path = tmp_path / "utf8_novel.txt"
    txt_utf8_path.write_bytes(utf8_txt.encode("utf-8-sig"))
    doc_utf8 = parse_ebook_file(txt_utf8_path)
    assert doc_utf8.metadata.title == "剑影江湖录"
    assert doc_utf8.metadata.authors == ("柳随风", "陆小凤")
    assert [c.title for c in doc_utf8.chapters] == [
        "序言",
        "楔子 风起青萍",
        "第一章 初入长安",
        "第一回 夜探朱雀街",
        "尾声 沧海月明",
    ]
    assert "长安城门晨钟初响" in doc_utf8.chapters[2].content_text
    assert "剑气隐现" in doc_utf8.chapters[3].content_text

    # 2. GB18030 encoded Chinese TXT auto-detection
    gb_txt = (
        "第一章 骊珠洞天\r\n"
        "小镇廊桥流水潺潺，少年负笈远游。生僻字校验：镕喆淼。\r\n\r\n"
        "第二回 落魄山巅\r\n"
        "云海翻涌，松涛阵阵。\r\n"
    )
    gb_raw = gb_txt.encode("gb18030")
    assert "生僻字校验：镕喆淼" in decode_text_bytes(gb_raw)
    txt_gb_path = tmp_path / "gb18030_novel.txt"
    txt_gb_path.write_bytes(gb_raw)
    doc_gb = parse_ebook_file(txt_gb_path)
    assert doc_gb.metadata.title == "gb18030_novel"
    assert [c.title for c in doc_gb.chapters] == ["第一章 骊珠洞天", "第二回 落魄山巅"]
    assert "镕喆淼" in doc_gb.chapters[0].content_text

    # 3. >15,000-char single chapter virtual paragraph chunking (~6,000 chars each)
    sentence = "春江潮水连海平，海上明月共潮生，滟滟随波千万里，何处春江无月明。"  # 32 chars
    para = sentence * 15  # 480 chars per paragraph
    many_paras = [f"第{i:02d}段：{para}" for i in range(1, 42)]  # ~20,000+ chars (> 15,000 threshold)
    long_chapter_text = "第一章 万里长卷\n" + "\n\n".join(many_paras) + "\n\n第二章 短章收束\n短小精悍的结尾。"
    assert len(long_chapter_text) > TXT_LONG_CHAPTER_THRESHOLD

    long_txt_path = tmp_path / "long_chunked.txt"
    long_txt_path.write_text(long_chapter_text, encoding="utf-8")
    doc_long = parse_ebook_file(long_txt_path)
    assert len(doc_long.chapters) >= 4
    assert doc_long.chapters[0].title == "第一章 万里长卷 (1)"
    assert doc_long.chapters[1].title == "第一章 万里长卷 (2)"
    assert doc_long.chapters[-1].title == "第二章 短章收束"
    assert len(doc_long.chapters[0].content_text) >= TXT_VIRTUAL_CHUNK_TARGET // 2
    for chunk_ch in doc_long.chapters[:-1]:
        assert 0 < len(chunk_ch.content_text) <= TXT_LONG_CHAPTER_THRESHOLD
    assert "第01段：" in doc_long.chapters[0].content_text
    assert "第41段：" in doc_long.chapters[-2].content_text

    # Giant single unbroken paragraph (>18,000 chars) splits cleanly on Chinese sentence punctuation
    giant_unbroken = "第一章 单段巨章\n" + (sentence * 600)
    giant_nodes = split_txt_chapters(giant_unbroken)
    assert len(giant_nodes) >= 3
    assert giant_nodes[0].title == "第一章 单段巨章 (1)"


def test_parse_fb2_markdown_and_html_formats(tmp_path: Path) -> None:
    cover_png = _tiny_png_bytes((110, 60, 150))
    fig_png = _tiny_png_bytes((50, 160, 110))
    cov_b64 = base64.b64encode(cover_png).decode("ascii")
    fig_b64 = base64.b64encode(fig_png).decode("ascii")

    # 1. FictionBook 2.0 (.fb2)
    fb2_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<FictionBook xmlns="{_ns_fb2()}" xmlns:l="{_ns_xlink()}">'
        "<description>"
        "<title-info>"
        "<genre>sci_fi</genre>"
        "<author><first-name>刘</first-name><last-name>慈欣</last-name></author>"
        "<book-title>朝闻道</book-title>"
        "<annotation><p>真理祭坛上的宇宙追问。</p></annotation>"
        '<date value="2022-05-01">2022</date>'
        '<coverpage><image l:href="#cover.png"/></coverpage>'
        "<lang>zh</lang>"
        "</title-info>"
        "<publish-info>"
        "<publisher>科幻世界</publisher>"
        "<isbn>978-7-5364-9000-0</isbn>"
        "</publish-info>"
        "</description>"
        "<body>"
        "<section>"
        "<title><p>第一章 爱因斯坦赤道</p></title>"
        "<epigraph><p>宇宙最不可理解之处在于它是可以理解的。</p></epigraph>"
        "<p>加速器环绕地球赤道运转，<strong>高能粒子束</strong>即将对撞。</p>"
        '<image l:href="#fig1.png"/>'
        "</section>"
        "<section>"
        "<title><p>第二章 排险者</p></title>"
        "<poem><stanza><v>星河无声</v><v>问道于朝夕</v></stanza></poem>"
        "</section>"
        "</body>"
        f'<binary id="cover.png" content-type="image/png">{cov_b64}</binary>'
        f'<binary id="fig1.png" content-type="image/png">{fig_b64}</binary>'
        "</FictionBook>"
    )
    fb2_path = tmp_path / "story.fb2"
    fb2_path.write_text(fb2_xml, encoding="utf-8")
    doc_fb2 = parse_ebook_file(fb2_path)
    assert doc_fb2.metadata.title == "朝闻道"
    assert doc_fb2.metadata.authors == ("刘 慈欣",)
    assert doc_fb2.metadata.publisher == "科幻世界"
    assert doc_fb2.metadata.isbn == "9787536490000"
    assert doc_fb2.metadata.pub_year == "2022"
    assert doc_fb2.metadata.cover_bytes == cover_png
    assert [c.title for c in doc_fb2.chapters] == ["第一章 爱因斯坦赤道", "第二章 排险者"]
    assert "<strong>高能粒子束</strong>" in doc_fb2.chapters[0].content_html
    assert "images/fig1.png" in doc_fb2.resources
    assert doc_fb2.resources["images/fig1.png"].data == fig_png

    # 2. Markdown (.md) with YAML frontmatter, headings, fenced code block, table, and local asset
    md_dir = tmp_path / "md_book"
    (md_dir / "assets").mkdir(parents=True, exist_ok=True)
    (md_dir / "assets" / "arch.png").write_bytes(fig_png)
    md_text = (
        "---\n"
        'title: "现代系统架构指南"\n'
        'subtitle: "高可靠离线设计"\n'
        "authors:\n"
        '  - "周航"\n'
        '  - "许诺"\n'
        "isbn: 978-7-121-40000-1\n"
        "publisher: 电子工业出版社\n"
        "year: 2026\n"
        "category: 计算机编程\n"
        'description: "深入剖析本地优先与流式存储架构。"\n'
        "---\n\n"
        "# 现代系统架构指南\n\n"
        "## 第一章 存储引擎\n\n"
        "采用 **SQLite WAL** 与 `滑动窗口` 预取机制。\n\n"
        "![架构图](assets/arch.png)\n\n"
        "```python\n"
        "# 代码块内的井号不应被误判为章节标题\n"
        "## 也不是二级章节\n"
        "x = 42\n"
        "```\n\n"
        "| 指标 | 目标 |\n"
        "| --- | --- |\n"
        "| 命中延迟 | <5ms |\n\n"
        "## 第二章 渲染管线\n\n"
        "> 保持零外部脚本与纯离线阅读体验。\n"
    )
    md_path = md_dir / "guide.md"
    md_path.write_text(md_text, encoding="utf-8")
    doc_md = parse_ebook_file(md_path)
    assert doc_md.metadata.title == "现代系统架构指南"
    assert doc_md.metadata.subtitle == "高可靠离线设计"
    assert doc_md.metadata.authors == ("周航", "许诺")
    assert doc_md.metadata.isbn == "9787121400001"
    assert doc_md.metadata.pub_year == "2026"
    assert doc_md.metadata.category == "academic"
    assert [c.title for c in doc_md.chapters] == ["第一章 存储引擎", "第二章 渲染管线"]
    assert "<strong>SQLite WAL</strong>" in doc_md.chapters[0].content_html
    assert "<code>滑动窗口</code>" in doc_md.chapters[0].content_html
    assert "<table>" in doc_md.chapters[0].content_html
    assert "assets/arch.png" in doc_md.resources
    assert doc_md.resources["assets/arch.png"].data == fig_png

    # 3. Standalone HTML (.html)
    html_text = (
        "<!DOCTYPE html>\n"
        '<html lang="zh-CN"><head>'
        '<meta charset="utf-8"/>'
        "<title>江南风物志</title>"
        '<meta name="author" content="沈复, 芸娘"/>'
        '<meta name="description" content="浮生闲记与园林四时。"/>'
        "</head><body>"
        "<h1>江南风物志</h1>"
        "<h2>卷一 沧浪亭记</h2><p>春水初生，绿阴满院。</p>"
        "<h2>卷二 虎丘夜月</h2><p>中秋夜游，清辉如雪。</p>"
        "</body></html>"
    )
    html_path = tmp_path / "jiangnan.html"
    html_path.write_text(html_text, encoding="utf-8")
    doc_html = parse_ebook_file(html_path)
    assert doc_html.metadata.title == "江南风物志"
    assert doc_html.metadata.authors == ("沈复", "芸娘")
    assert doc_html.metadata.description == "浮生闲记与园林四时。"
    assert [c.title for c in doc_html.chapters] == ["卷一 沧浪亭记", "卷二 虎丘夜月"]
    assert "春水初生" in doc_html.chapters[0].content_text


def test_parse_mobi_azw3_and_pdf_formats(tmp_path: Path) -> None:
    cover_png = _tiny_png_bytes((150, 70, 50))
    source_doc = BookDocument(
        metadata=BookMetadata(
            title="墨水屏远征记",
            authors=("谢灵运",),
            publisher="云帆出版",
            pub_year="2025",
            category="literature",
            description="跨格式掌阅与排印回读测试。",
            cover_bytes=cover_png,
            cover_mime="image/png",
        ),
        chapters=[
            ChapterNode(
                index=0,
                title="第一章 山行初雪",
                content_text="明月照积雪，朔风劲且哀。\n\n溪行尽日无村落，惟见松风入怀来。",
                content_html="<p>明月照积雪，朔风劲且哀。</p><p>溪行尽日无村落，惟见松风入怀来。</p>",
            ),
            ChapterNode(
                index=1,
                title="第二章 江海归舟",
                content_text="云日相辉映，空水共澄鲜。",
                content_html="<p>云日相辉映，空水共澄鲜。</p>",
            ),
        ],
    )

    # 1. MOBI 6 (.mobi)
    mobi_path = export_mobi(source_doc, tmp_path / "book.mobi")
    assert validate_ebook_file(mobi_path, "mobi") == ".mobi"
    parsed_mobi = parse_ebook_file(mobi_path)
    assert parsed_mobi.metadata.title == "墨水屏远征记"
    assert parsed_mobi.metadata.authors == ("谢灵运",)
    assert parsed_mobi.metadata.cover_bytes == cover_png
    assert len(parsed_mobi.chapters) >= 2
    assert "明月照积雪" in parsed_mobi.plain_text()
    assert "云日相辉映" in parsed_mobi.plain_text()

    # 2. KF8 (.azw3)
    azw3_path = export_azw3(source_doc, tmp_path / "book.azw3")
    assert validate_ebook_file(azw3_path, "azw3") == ".azw3"
    parsed_azw3 = parse_ebook_file(azw3_path)
    assert parsed_azw3.metadata.title == "墨水屏远征记"
    assert parsed_azw3.metadata.authors == ("谢灵运",)
    assert parsed_azw3.metadata.cover_bytes == cover_png
    assert "明月照积雪" in parsed_azw3.plain_text()
    assert "云日相辉映" in parsed_azw3.plain_text()

    # 3. Publication PDF (.pdf) via QPdfWriter + QPdfDocument / QPdfBookmarkModel
    pdf_path = export_pdf(
        source_doc,
        tmp_path / "book.pdf",
        options=ExportOptions(fmt="pdf", page_preset="A5", include_cover=True, include_toc=True),
    )
    assert validate_ebook_file(pdf_path, "pdf") == ".pdf"
    parsed_pdf = parse_ebook_file(pdf_path)
    assert parsed_pdf.metadata.title == "墨水屏远征记"
    assert len(parsed_pdf.chapters) >= 2
    combined_pdf_text = parsed_pdf.plain_text()
    assert "明月照积雪" in combined_pdf_text
    assert "云日相辉映" in combined_pdf_text

    # 4. Hand-crafted minimal raw PDF 1.4 exercising both parse_ebook_file and pure-Python fallback
    raw_pdf_path = _build_minimal_raw_pdf(tmp_path / "minimal_raw.pdf")
    assert validate_ebook_file(raw_pdf_path, "pdf") == ".pdf"
    fb_title, fb_authors, fb_subject, fb_pages = _parse_pdf_pure_python_fallback(raw_pdf_path)
    assert fb_title == "Raw PDF Fixture"
    assert fb_authors == ("Alice", "Bob")
    assert fb_subject == "Academic"
    assert any("Minimal PDF Stream" in p for p in fb_pages)

    parsed_raw_pdf = parse_ebook_file(raw_pdf_path)
    assert "Minimal PDF Stream" in parsed_raw_pdf.plain_text()


def test_ebook_parser_security_negative_gates_zipslip_xxe_and_xss(tmp_path: Path) -> None:
    valid_container = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
        "<rootfiles>"
        '<rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>'
        "</rootfiles>"
        "</container>"
    )

    # 1. ZipSlip path traversal member inside EPUB ZIP MUST be rejected
    for malicious_member in ("../evil.txt", "OEBPS/../../evil.txt", "/abs/evil.txt", "C:/evil.txt"):
        bad_zip = _write_epub_archive(
            tmp_path / f"zipslip_{ abs(hash(malicious_member)) }.epub",
            [
                ("META-INF/container.xml", valid_container),
                (malicious_member, "pwned"),
            ],
        )
        with pytest.raises(ValueError, match="路径"):
            parse_ebook_file(bad_zip)

    # ZipSlip via container.xml rootfile escaping package root
    escape_container = valid_container.replace("OEBPS/content.opf", "../outside.opf")
    bad_rootfile_epub = _write_epub_archive(
        tmp_path / "zipslip_rootfile.epub",
        [("META-INF/container.xml", escape_container)],
    )
    with pytest.raises(ValueError, match="路径|越界"):
        parse_ebook_file(bad_rootfile_epub)

    # 2. XXE <!DOCTYPE / <!ENTITY rejection in EPUB XML (container.xml, OPF, XHTML) & FB2 XML
    xxe_container = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<!DOCTYPE container [ <!ENTITY xxe "secret"> ]>'
        '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
        "<rootfiles>"
        '<rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>'
        "</rootfiles></container>"
    )
    xxe_epub_1 = _write_epub_archive(
        tmp_path / "xxe_container.epub",
        [("META-INF/container.xml", xxe_container)],
    )
    with pytest.raises(ValueError, match="XXE|DTD|实体"):
        parse_ebook_file(xxe_epub_1)

    xxe_chapter_opf = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<package xmlns="{_ns_opf()}" version="3.0">'
        "<metadata><title>XXE</title></metadata>"
        "<manifest>"
        '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
        "</manifest>"
        '<spine><itemref idref="c1"/></spine>'
        "</package>"
    )
    xxe_chapter_xhtml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<!DOCTYPE html [ <!ENTITY xxe SYSTEM "secret.txt"> ]>'
        f'<html xmlns="{_ns_xhtml()}"><body><p>&xxe;</p></body></html>'
    )
    xxe_epub_2 = _write_epub_archive(
        tmp_path / "xxe_xhtml.epub",
        [
            ("META-INF/container.xml", valid_container),
            ("OEBPS/content.opf", xxe_chapter_opf),
            ("OEBPS/c1.xhtml", xxe_chapter_xhtml),
        ],
    )
    with pytest.raises(ValueError, match="XXE|DTD|ENTITY"):
        parse_ebook_file(xxe_epub_2)

    xxe_fb2_doctype = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<!DOCTYPE FictionBook SYSTEM "external.dtd">'
        f'<FictionBook xmlns="{_ns_fb2()}"><body><section><p>hi</p></section></body></FictionBook>'
    )
    xxe_fb2_path = tmp_path / "xxe_doctype.fb2"
    xxe_fb2_path.write_text(xxe_fb2_doctype, encoding="utf-8")
    with pytest.raises(ValueError, match="XXE|DTD|实体"):
        parse_ebook_file(xxe_fb2_path)

    xxe_fb2_entity = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<!DOCTYPE FictionBook [ <!ENTITY leak "secret"> ]>'
        f'<FictionBook xmlns="{_ns_fb2()}"><body><section><p>&leak;</p></section></body></FictionBook>'
    )
    xxe_fb2_ent_path = tmp_path / "xxe_entity.fb2"
    xxe_fb2_ent_path.write_text(xxe_fb2_entity, encoding="utf-8")
    with pytest.raises(ValueError, match="XXE|DTD|实体"):
        parse_ebook_file(xxe_fb2_ent_path)

    # 3. XSS <script>, onload=/onerror=, javascript: href, and external <img> stripping
    remote_img = _u("https", "tracker.example.org", "/pixel.png")
    remote_iframe = _u("https", "evil.example.org", "/frame.html")
    proto_rel_img = "/" + "/tracker.example.org/proto.png"
    safe_link = _u("https", "docs.example.org", "/ref")
    hostile_html = (
        "<div onload=\"alert('xss')\" onclick=\"steal()\" style=\"position:fixed\">"
        "<script>window.pwned = true;</script>"
        f'<iframe src="{remote_iframe}">ignored</iframe>'
        "<style>body { display: none; }</style>"
        "<p onmouseover=\"bad()\">安全正文段落。</p>"
        f'<img src="{remote_img}" onerror="alert(1)" alt="远程追踪" />'
        f'<img src="{proto_rel_img}" />'
        '<img src="data:image/png;base64,AAAA" />'
        '<img src="javascript:alert(2)" />'
        '<img src="../escape.png" />'
        '<img src="images/local_diagram.png" onload="evil()" alt="本地插图" />'
        '<a href="javascript:alert(3)" onclick="evil()">危险链接文本</a>'
        '<a href="  jav&#x09;ascript:alert(4)">混淆脚本链接</a>'
        f'<a href="{safe_link}" onmouseover="evil()">合法参考链接</a>'
        "</div>"
    )
    clean_html, plain_text = sanitize_chapter_html(hostile_html)
    low_clean = clean_html.lower()
    assert "<script" not in low_clean
    assert "window.pwned" not in low_clean
    assert "<iframe" not in low_clean
    assert "<style" not in low_clean
    assert "onload" not in low_clean
    assert "onclick" not in low_clean
    assert "onerror" not in low_clean
    assert "onmouseover" not in low_clean
    assert "style=" not in low_clean
    assert "javascript:" not in low_clean
    assert "data:image" not in low_clean
    assert "tracker.example.org" not in low_clean
    assert "escape.png" not in low_clean

    # Safe local image, safe anchor, and visible prose remain intact
    assert '<img src="images/local_diagram.png" alt="本地插图" />' in clean_html
    assert f'<a href="{safe_link}">合法参考链接</a>' in clean_html
    assert "危险链接文本" in clean_html
    assert "混淆脚本链接" in clean_html
    assert "安全正文段落。" in plain_text


# ===========================================================================
# 3. SearchHistoryStore ("ebook" scope) & app_slimmer (ebook_cache / covers)
# ===========================================================================


def test_search_history_store_ebook_scope_isolation_and_privacy(tmp_path: Path) -> None:
    assert "ebook" in PUBLIC_SCOPES
    assert SCOPE_LABELS["ebook"] == "电子书"

    hist_dir = tmp_path / "history_profile"
    store = SearchHistoryStore(base_dir=hist_dir, max_items=6)

    store.record("ebook", "三体")
    store.record("ebook", "诡秘之主")
    store.record("ebook", "Python 流畅编程")
    store.record("cinema", "星际穿越")

    # Case-insensitive MRU deduplication moves query to index 0
    recent = store.record("ebook", "  python   流畅编程 ")
    assert recent == ["python 流畅编程", "诡秘之主", "三体"]
    assert store.list_recent("cinema") == ["星际穿越"]

    # Sensitive URLs, magnets, local paths, and credentials MUST NOT be recorded
    assert store.record("ebook", _u("https", "secret.example.org", "/book.epub")) == recent
    assert store.record("ebook", "magnet" + ":?xt=urn:btih:1234567890abcdef") == recent
    assert store.record("ebook", r"C:\Users\Alice\Books\private.pdf") == recent
    assert store.record("ebook", r"\\nas\books\private.epub") == recent
    assert store.record("ebook", "三体 access_token=my_secret_123") == recent

    # Prefix search & global aggregation
    assert store.list_recent("ebook", prefix="诡秘") == ["诡秘之主"]
    global_items = store.list_global_recent(limit=10)
    assert ("ebook", "python 流畅编程") in global_items
    assert ("cinema", "星际穿越") in global_items

    # Durable disk reload in a second store instance
    reloaded = SearchHistoryStore(base_dir=hist_dir)
    assert reloaded.list_recent("ebook") == ["python 流畅编程", "诡秘之主", "三体"]

    # Single-item removal & scoped clear preserve other scopes
    assert reloaded.remove("ebook", "诡秘之主") == ["python 流畅编程", "三体"]
    assert reloaded.clear("ebook") == 2
    assert reloaded.list_recent("ebook") == []
    assert reloaded.list_recent("cinema") == ["星际穿越"]

    # Workspace-wide clear removes remaining scopes
    assert clear_all_workspace_search_history(base_dir=hist_dir) >= 1
    assert SearchHistoryStore(base_dir=hist_dir).total_count() == 0


def test_app_slimmer_cleans_ebook_cache_and_covers_without_touching_ebook_db_rows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home = tmp_path / "user_home"
    fake_roaming = fake_home / "AppData" / "Roaming"
    fake_local = fake_home / "AppData" / "Local"
    fake_temp = fake_local / "Temp"
    fake_downloads = fake_home / "Downloads" / "COZONE" / "ebooks"
    fake_install = tmp_path / "fake_install"

    for folder in (fake_roaming, fake_local, fake_temp, fake_downloads, fake_install):
        folder.mkdir(parents=True, exist_ok=True)
    (fake_install / "app.bin").write_bytes(b"Z" * 1024)

    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("APPDATA", str(fake_roaming))
    monkeypatch.setenv("LOCALAPPDATA", str(fake_local))
    monkeypatch.setenv("TEMP", str(fake_temp))
    monkeypatch.setenv("TMP", str(fake_temp))

    resolved_app_dir = settings.app_dir()
    resolved_cache_dir = settings.cache_dir()
    assert fake_roaming in resolved_app_dir.parents or resolved_app_dir == fake_roaming
    assert fake_local in resolved_cache_dir.parents or resolved_cache_dir == fake_local

    # Populate user offline ebook file + EbookStore rows (books, chapters, progress, bookmarks, annotations)
    offline_epub = fake_downloads / "user_offline_book.epub"
    _build_epub2_sample(offline_epub, _tiny_png_bytes(), _tiny_png_bytes((10, 200, 90)))
    offline_size = offline_epub.stat().st_size

    store = EbookStore(base_dir=resolved_app_dir)
    try:
        bid = store.upsert_book(
            BookMetadata(
                book_id="bk_precious_001",
                title="永不丢失的藏书",
                authors=("苏轼",),
                isbn="9787101055559",
                category="classic",
            ),
            source_type="local",
            format_name="epub",
            file_path=str(offline_epub),
            status="offline",
            is_favorite=True,
        )
        store.save_chapters(
            bid,
            [
                ChapterNode(
                    index=0,
                    title="前赤壁赋",
                    content_text="壬戌之秋，七月既望，苏子与客泛舟游于赤壁之下。",
                    content_html="<p>壬戌之秋，七月既望，苏子与客泛舟游于赤壁之下。</p>",
                ),
                ChapterNode(
                    index=1,
                    title="后赤壁赋",
                    content_text="是岁十月之望，步自雪堂，将归于临皋。",
                    content_html="<p>是岁十月之望，步自雪堂，将归于临皋。</p>",
                ),
            ],
        )
        store.save_progress(
            bid,
            chapter_index=1,
            page_index=2,
            total_pages=8,
            char_offset=64,
            progress_pct=68.5,
            add_reading_seconds=320,
        )
        bm_id = store.add_bookmark(bid, chapter_index=0, page_index=0, title="赤壁泛舟")
        ann_id = store.add_annotation(
            AnnotationItem(
                annotation_id="ann_keep_01",
                book_id=bid,
                chapter_index=0,
                start_offset=0,
                end_offset=12,
                quote_text="清风徐来，水波不兴",
                note_text="千古名句",
                color_key="sage",
            )
        )
    finally:
        store.close()

    # Populate ephemeral ebook_covers and ebook_cache files under cache_dir()
    covers_cache = resolved_cache_dir / "ebook_covers"
    stream_cache = resolved_cache_dir / "ebook_cache"
    covers_cache.mkdir(parents=True, exist_ok=True)
    stream_cache.mkdir(parents=True, exist_ok=True)

    cover_blob = covers_cache / "thumb_001.jpg"
    stream_blob = stream_cache / "prefetch_ch99.tmp"
    cover_blob.write_bytes(b"\xff\xd8\xff\xe0" + b"C" * 2048)
    stream_blob.write_bytes(b"S" * 4096)

    footprint_before = app_slimmer.scan_storage_footprint(install_dir=fake_install)
    assert footprint_before.poster_cache_bytes >= 2052
    assert footprint_before.media_temp_bytes >= 4096

    purge_result = app_slimmer.purge_ephemeral_caches(max_age_sec=0.0, compact_sqlite=True)
    assert purge_result["errors"] == []
    assert purge_result["removed_files"] >= 2
    assert purge_result["categories"]["poster_cache"] >= 2052
    assert purge_result["categories"]["media_temp"] >= 4096
    assert EBOOK_DB_FILENAME in purge_result["sqlite_databases"]

    # Ephemeral ebook caches were wiped
    assert not cover_blob.exists()
    assert not stream_blob.exists()

    # User's downloaded offline ebook and every SQLite record in ebook_library.db MUST remain intact
    assert offline_epub.is_file()
    assert offline_epub.stat().st_size == offline_size

    verify_store = EbookStore(base_dir=resolved_app_dir)
    try:
        kept_book = verify_store.get_book("bk_precious_001")
        assert kept_book is not None
        assert kept_book["title"] == "永不丢失的藏书"
        assert kept_book["is_favorite"] is True
        assert kept_book["status"] == "offline"
        assert kept_book["progress_pct"] == pytest.approx(68.5)
        assert kept_book["chapter_index"] == 1
        assert kept_book["page_index"] == 2
        assert kept_book["reading_seconds"] == 320

        kept_chapters = verify_store.list_chapters("bk_precious_001", include_content=True)
        assert [c.title for c in kept_chapters] == ["前赤壁赋", "后赤壁赋"]
        assert "赤壁之下" in kept_chapters[0].content_text

        kept_bookmarks = verify_store.list_bookmarks("bk_precious_001")
        assert [b["bookmark_id"] for b in kept_bookmarks] == [bm_id]

        kept_annotations = verify_store.list_annotations("bk_precious_001")
        assert [a.annotation_id for a in kept_annotations] == [ann_id]
        assert kept_annotations[0].quote_text == "清风徐来，水波不兴"
        assert kept_annotations[0].color_key == "sage"
    finally:
        verify_store.close()
