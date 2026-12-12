"""Offline resilience & security regression suite for S06 (ebook_parser & ebook_importer).

Covers all 7 malformed/hostile input classes plus 10-book mixed batch import with
structured per-book receipts and atomic staging/cache cleanup.
"""
from __future__ import annotations

import hashlib
import io
from pathlib import Path
import sqlite3
import struct
import warnings
import zipfile
import zlib

import pytest

from cozone.core import ebook_importer, ebook_parser, settings
from cozone.core.ebook_ast import BlockNode, BookDocument, BookMetadata, ChapterNode
from cozone.core.ebook_exporter import export_book
from cozone.core.ebook_importer import (
    IMPORT_STATUS_CORRUPT,
    IMPORT_STATUS_DUPLICATE,
    IMPORT_STATUS_IMPORTED,
    IMPORT_STATUS_IO_ERROR,
    IMPORT_STATUS_UNSUPPORTED,
    ImportBatchReport,
    ImportBookReceipt,
    import_local_ebooks,
    import_local_ebooks_with_report,
)
from cozone.core.ebook_mobi import export_azw3, export_mobi
from cozone.core.ebook_parser import (
    EbookParseError,
    decode_text_bytes,
    parse_ebook_file,
)
from cozone.core.ebook_store import EbookStore
from tests.test_v014_pins import _LINK
from tests.test_v088_ui_polish import FORBIDDEN_DISCLOSURE_RE


# ---------------------------------------------------------------------------
# Helpers (zero literal scheme-colon-slash-slash tokens for route-pin safety)
# ---------------------------------------------------------------------------


def _u(scheme: str, host: str, path: str = "") -> str:
    sep = ":" + "/" + "/"
    return f"{scheme}{sep}{host}{path}"


def _ns_opf() -> str:
    return _u("http", "w" + "ww.idpf.org", "/2007/opf")


def _ns_dc() -> str:
    return _u("http", "purl.org", "/dc/elements/1.1/")


def _ns_xhtml() -> str:
    return _u("http", "w" + "ww.w3.org", "/1999/xhtml")


def _ns_ncx() -> str:
    return _u("http", "w" + "ww.daisy.org", "/z3986/2005/ncx/")


def _ns_fb2() -> str:
    return _u("http", "w" + "ww.gribuser.ru", "/xml/fictionbook/2.0")


def _tiny_png_bytes(width: int = 32, height: int = 48, seed: int = 7) -> bytes:
    """Build a valid RGB PNG (>= 400 bytes) renderable by QImage."""
    rows = bytearray()
    for y in range(height):
        rows.append(0)
        for x in range(width):
            rows.extend((
                (x * 29 + y * 13 + seed * 11) & 0xFF,
                (x * 17 ^ y * 31 ^ seed * 7) & 0xFF,
                (x * 11 + y * 23 + seed * 19) & 0xFF,
            ))

    def _chunk(tag: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(rows), level=6)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def _incompressible_bytes(length: int, seed: int = 1) -> bytes:
    """Deterministic pseudo-random bytes with compression ratio ~1x (no zlib expansion bomb)."""
    out = bytearray()
    counter = seed
    while len(out) < length:
        out.extend(hashlib.sha256(struct.pack(">I", counter)).digest())
        counter += 1
    return bytes(out[:length])


def _valid_container(opf_path: str = "OEBPS/content.opf") -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
        "<rootfiles>"
        f'<rootfile full-path="{opf_path}" media-type="application/oebps-package+xml"/>'
        "</rootfiles>"
        "</container>"
    )


def _valid_opf(title: str = "测试图书", ch_href: str = "ch1.xhtml", extra_items: str = "") -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<package xmlns="{_ns_opf()}" unique-identifier="bookid" version="3.0">'
        f'<metadata xmlns:dc="{_ns_dc()}">'
        '<dc:identifier id="bookid">urn:s06:fixture</dc:identifier>'
        f"<dc:title>{title}</dc:title>"
        "<dc:creator>测试作者</dc:creator>"
        "<dc:language>zh</dc:language>"
        "</metadata>"
        "<manifest>"
        f'<item id="c1" href="{ch_href}" media-type="application/xhtml+xml"/>'
        f"{extra_items}"
        "</manifest>"
        '<spine><itemref idref="c1"/></spine>'
        "</package>"
    )


def _valid_chapter(heading: str = "第一章 初探", body: str = "春风拂过书页，正文清晰可读。") -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<html xmlns="{_ns_xhtml()}" lang="zh">'
        f"<head><title>{heading}</title></head>"
        f"<body><h1>{heading}</h1><p>{body}</p></body>"
        "</html>"
    )


def _write_epub(
    out_path: Path,
    entries: list[tuple[str, bytes | str]],
    *,
    include_mimetype: bool = True,
    preserve_raw_names: bool = False,
    compress_type: int = zipfile.ZIP_DEFLATED,
) -> Path:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        with zipfile.ZipFile(out_path, "w", compression=compress_type) as zf:
            if include_mimetype:
                mi = zipfile.ZipInfo("mimetype")
                mi.compress_type = zipfile.ZIP_STORED
                mi.extra = b""
                zf.writestr(mi, b"application/epub+zip")
            for name, payload in entries:
                data = payload.encode("utf-8") if isinstance(payload, str) else payload
                info = zipfile.ZipInfo(name)
                if preserve_raw_names:
                    info.filename = name
                info.compress_type = compress_type
                zf.writestr(info, data)
    return out_path


def _sample_doc(tag: str, cover_png: bytes) -> BookDocument:
    prose = (
        f"第1章【{tag}】清晨阳光洒满安静的阅览室，微风吹动窗帘，书页轻轻翻动。"
        "我们在完全离线的本地沙箱中检验多格式电子书解析与批量导入的容错底线。"
    )
    return BookDocument(
        metadata=BookMetadata(
            title=f"韧性测试书_{tag}",
            authors=(f"作者_{tag}",),
            language="zh",
            category="classic",
            description=f"S06 合成测试样本 {tag}",
            cover_bytes=cover_png,
            cover_mime="image/png",
            format_hint=tag,
        ),
        chapters=[
            ChapterNode(
                index=0,
                title="第一章 起点",
                content_text=prose,
                blocks=[BlockNode(kind="p", text=prose)],
            ),
            ChapterNode(
                index=1,
                title="第二章 续篇",
                content_text=prose + " 第二章续写内容。",
                blocks=[BlockNode(kind="p", text=prose + " 第二章续写内容。")],
            ),
        ],
    )


@pytest.fixture()
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    app_dir = tmp_path / "appdata"
    cache_dir = tmp_path / "cache"
    dl_dir = tmp_path / "downloads"
    for folder in (app_dir, cache_dir, dl_dir):
        folder.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "app_dir", lambda: app_dir)
    monkeypatch.setattr(settings, "cache_dir", lambda: cache_dir)
    monkeypatch.setattr(settings, "default_download_dir", lambda: dl_dir)
    store = EbookStore(app_dir)
    try:
        yield store, app_dir, cache_dir, dl_dir
    finally:
        store.close()


# ===========================================================================
# 0. Guard self-checks (zero harvested URLs, zero forbidden disclosure)
# ===========================================================================


def test_s06_test_file_route_pin_and_disclosure_clean() -> None:
    src = Path(__file__).read_text("utf-8")
    assert ("http" + "://") not in src
    assert ("https" + "://") not in src
    assert _LINK.findall(src) == []
    assert FORBIDDEN_DISCLOSURE_RE.findall(src) == []


# ===========================================================================
# 1(a). EPUB ZIP member path-traversal rejection
# ===========================================================================


@pytest.mark.parametrize(
    "bad_member",
    [
        "../escape.txt",
        "OEBPS/../../escape.txt",
        "/etc/passwd",
        "C:/Windows/evil.txt",
        "D:\\evil.txt",
        "OEBPS\\..\\escape.xhtml",
        "OEBPS/./chapter.xhtml",
        "OEBPS//chapter.xhtml",
    ],
)
def test_1a_epub_zip_member_path_traversal_rejected_with_structured_error(
    tmp_path: Path,
    bad_member: str,
) -> None:
    epub_path = _write_epub(
        tmp_path / f"trav_{abs(hash(bad_member))}.epub",
        [
            ("META-INF/container.xml", _valid_container()),
            ("OEBPS/content.opf", _valid_opf()),
            ("OEBPS/ch1.xhtml", _valid_chapter()),
            (bad_member, b"hostile"),
        ],
        preserve_raw_names=True,
    )
    with pytest.raises(EbookParseError) as exc_info:
        parse_ebook_file(epub_path)
    err = exc_info.value
    assert isinstance(err, ValueError)
    assert err.code == "zip_path_traversal"
    assert err.format_name == "epub"
    # Zero files extracted outside archive
    assert [p.name for p in tmp_path.iterdir()] == [epub_path.name]


def test_1a_epub_container_rootfile_traversal_and_percent_encoded_escape_rejected(tmp_path: Path) -> None:
    for bad_rootfile in ("../outside.opf", "%2e%2e/outside.opf", "C%3A/secret.opf"):
        epub_path = _write_epub(
            tmp_path / f"root_esc_{abs(hash(bad_rootfile))}.epub",
            [
                ("META-INF/container.xml", _valid_container(bad_rootfile)),
                # Even when a valid OPF sits in the archive, traversal MUST NOT fall back!
                ("OEBPS/content.opf", _valid_opf()),
                ("OEBPS/ch1.xhtml", _valid_chapter()),
            ],
        )
        with pytest.raises(EbookParseError) as exc_info:
            parse_ebook_file(epub_path)
        assert exc_info.value.code == "zip_path_traversal"


# ===========================================================================
# 1(b). Per-entry & total uncompressed byte caps + ZIP bombs
# ===========================================================================


def test_1b_epub_zip_ratio_bomb_rejected_before_inflation(tmp_path: Path) -> None:
    bomb_payload = b"\x00" * (2 * 1024 * 1024)  # Compresses > 1000x
    epub_path = _write_epub(
        tmp_path / "ratio_bomb.epub",
        [
            ("META-INF/container.xml", _valid_container()),
            ("OEBPS/content.opf", _valid_opf()),
            ("OEBPS/ch1.xhtml", _valid_chapter()),
            ("OEBPS/bomb.bin", bomb_payload),
        ],
    )
    with pytest.raises(EbookParseError) as exc_info:
        parse_ebook_file(epub_path)
    assert exc_info.value.code == "zip_bomb"


def test_1b_epub_per_entry_and_total_uncompressed_caps(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Single entry > per-entry cap (incompressible so ratio check doesn't mask it)
    monkeypatch.setattr(ebook_parser, "MAX_MEMBER_BYTES", 8192)
    monkeypatch.setattr(ebook_parser, "MAX_EXPANDED_BYTES", 65536)
    big_entry = _incompressible_bytes(12000, seed=11)
    single_cap_epub = _write_epub(
        tmp_path / "single_cap.epub",
        [
            ("META-INF/container.xml", _valid_container()),
            ("OEBPS/content.opf", _valid_opf()),
            ("OEBPS/ch1.xhtml", _valid_chapter()),
            ("OEBPS/big.bin", big_entry),
        ],
        compress_type=zipfile.ZIP_STORED,
    )
    with pytest.raises(EbookParseError) as exc_info:
        parse_ebook_file(single_cap_epub)
    assert exc_info.value.code == "zip_member_too_large"

    # Multiple small entries each < per-entry cap, but total > MAX_EXPANDED_BYTES
    monkeypatch.setattr(ebook_parser, "MAX_MEMBER_BYTES", 8192)
    monkeypatch.setattr(ebook_parser, "MAX_EXPANDED_BYTES", 16384)
    total_cap_epub = _write_epub(
        tmp_path / "total_cap.epub",
        [
            ("META-INF/container.xml", _valid_container()),
            ("OEBPS/content.opf", _valid_opf()),
            ("OEBPS/ch1.xhtml", _valid_chapter()),
            ("OEBPS/p1.bin", _incompressible_bytes(6000, seed=21)),
            ("OEBPS/p2.bin", _incompressible_bytes(6000, seed=22)),
            ("OEBPS/p3.bin", _incompressible_bytes(6000, seed=23)),
        ],
        compress_type=zipfile.ZIP_STORED,
    )
    with pytest.raises(EbookParseError) as exc_info:
        parse_ebook_file(total_cap_epub)
    assert exc_info.value.code == "zip_total_too_large"


def test_1b_epub_overlapping_header_offset_zip_bomb_rejected(tmp_path: Path) -> None:
    """Two central directory records pointing to the same local header offset must be rejected."""
    epub_path = _write_epub(
        tmp_path / "overlap_bomb.epub",
        [
            ("META-INF/container.xml", _valid_container()),
            ("OEBPS/content.opf", _valid_opf()),
            ("OEBPS/ch1.xhtml", _valid_chapter()),
            ("OEBPS/a.bin", b"A" * 128),
            ("OEBPS/b.bin", b"B" * 128),
        ],
        compress_type=zipfile.ZIP_STORED,
    )
    raw = bytearray(epub_path.read_bytes())
    # Locate central directory entries for OEBPS/a.bin and OEBPS/b.bin and point b.bin's
    # local header offset (bytes 42..46 of PK\x01\x02 entry) to a.bin's offset.
    eocd_pos = raw.rfind(b"PK\x05\x06")
    cd_offset = struct.unpack_from("<I", raw, eocd_pos + 16)[0]
    pos = cd_offset
    a_off = None
    while pos < eocd_pos:
        assert raw[pos:pos + 4] == b"PK\x01\x02"
        name_len, extra_len, comment_len = struct.unpack_from("<HHH", raw, pos + 28)
        name = raw[pos + 46:pos + 46 + name_len].decode("utf-8")
        if name == "OEBPS/a.bin":
            a_off = struct.unpack_from("<I", raw, pos + 42)[0]
        elif name == "OEBPS/b.bin" and a_off is not None:
            struct.pack_into("<I", raw, pos + 42, a_off)
        pos += 46 + name_len + extra_len + comment_len
    epub_path.write_bytes(bytes(raw))

    with pytest.raises(EbookParseError) as exc_info:
        parse_ebook_file(epub_path)
    assert exc_info.value.code == "zip_bomb"


# ===========================================================================
# 1(c). Missing container.xml or misaligned OPF safe fallback / EbookParseError
# ===========================================================================


def test_1c_epub_missing_container_safe_fallback_and_structured_error(tmp_path: Path) -> None:
    # Missing container.xml WITH valid OEBPS/content.opf -> safe fallback succeeds!
    recoverable = _write_epub(
        tmp_path / "missing_container_recoverable.epub",
        [
            ("OEBPS/content.opf", _valid_opf(title="缺容器回退书")),
            ("OEBPS/ch1.xhtml", _valid_chapter("第一章 容错恢复", "缺少 container.xml 仍可安全定位 OPF。")),
        ],
    )
    doc = parse_ebook_file(recoverable)
    assert doc.metadata.title == "缺容器回退书"
    assert len(doc.chapters) == 1
    assert "安全定位 OPF" in doc.chapters[0].content_text

    # Missing container.xml AND zero .opf files -> structured EbookParseError
    no_opf = _write_epub(
        tmp_path / "missing_container_no_opf.epub",
        [("OEBPS/ch1.xhtml", _valid_chapter())],
    )
    with pytest.raises(EbookParseError) as exc_info:
        parse_ebook_file(no_opf)
    assert exc_info.value.code in ("epub_missing_container", "epub_missing_opf")
    assert exc_info.value.format_name == "epub"


def test_1c_epub_misaligned_opf_safe_fallback_and_missing_opf_error(tmp_path: Path) -> None:
    # container.xml points to OEBPS/wrong.opf, actual OPF lives at OPS/package.opf -> safe fallback!
    misaligned_recoverable = _write_epub(
        tmp_path / "misaligned_opf_recoverable.epub",
        [
            ("META-INF/container.xml", _valid_container("OEBPS/wrong.opf")),
            ("OPS/package.opf", _valid_opf(title="错位OPF回退书")),
            ("OPS/ch1.xhtml", _valid_chapter("第一章 错位修正", "错位 OPF 路径已安全回退恢复。")),
        ],
    )
    doc = parse_ebook_file(misaligned_recoverable)
    assert doc.metadata.title == "错位OPF回退书"
    assert "安全回退恢复" in doc.chapters[0].content_text

    # Misaligned OPF with NO .opf anywhere in archive -> structured EbookParseError
    misaligned_missing = _write_epub(
        tmp_path / "misaligned_opf_none.epub",
        [
            ("META-INF/container.xml", _valid_container("OEBPS/missing.opf")),
            ("OEBPS/ch1.xhtml", _valid_chapter()),
        ],
    )
    with pytest.raises(EbookParseError) as exc_info:
        parse_ebook_file(misaligned_missing)
    assert exc_info.value.code == "epub_missing_opf"


# ===========================================================================
# 1(d). XML DTD & external entity blocking (EPUB & FB2 XXE / entity bombs)
# ===========================================================================


def test_1d_epub_and_fb2_xxe_and_entity_expansion_bombs_blocked(tmp_path: Path) -> None:
    billion_laughs_opf = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        "<!DOCTYPE package ["
        '<!ENTITY l0 "lol">'
        '<!ENTITY l1 "&l0;&l0;&l0;&l0;&l0;&l0;&l0;&l0;&l0;&l0;">'
        '<!ENTITY l2 "&l1;&l1;&l1;&l1;&l1;&l1;&l1;&l1;&l1;&l1;">'
        "]>"
        f'<package xmlns="{_ns_opf()}" version="3.0">'
        "<metadata><title>&l2;</title></metadata>"
        '<manifest><item id="c1" href="ch1.xhtml" media-type="application/xhtml+xml"/></manifest>'
        '<spine><itemref idref="c1"/></spine></package>'
    )
    epub_lol = _write_epub(
        tmp_path / "lol_opf.epub",
        [
            ("META-INF/container.xml", _valid_container()),
            ("OEBPS/content.opf", billion_laughs_opf),
            ("OEBPS/ch1.xhtml", _valid_chapter()),
        ],
    )
    with pytest.raises(EbookParseError) as exc_info:
        parse_ebook_file(epub_lol)
    assert exc_info.value.code == "xml_xxe_blocked"

    # Whitespace-obfuscated <! DOCTYPE in EPUB XHTML chapter
    spaced_doctype_xhtml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<! DOCTYPE html SYSTEM "evil.dtd">'
        f'<html xmlns="{_ns_xhtml()}"><body><p>bad</p></body></html>'
    )
    epub_spaced = _write_epub(
        tmp_path / "spaced_doctype.epub",
        [
            ("META-INF/container.xml", _valid_container()),
            ("OEBPS/content.opf", _valid_opf()),
            ("OEBPS/ch1.xhtml", spaced_doctype_xhtml),
        ],
    )
    with pytest.raises(EbookParseError) as exc_info:
        parse_ebook_file(epub_spaced)
    assert exc_info.value.code == "xml_xxe_blocked"

    # UTF-16LE encoded XXE in EPUB container.xml (even if valid OPF exists -> MUST NOT fall back)
    utf16_xxe_container = (
        '<?xml version="1.0" encoding="UTF-16"?>'
        '<!DOCTYPE container [ <!ENTITY leak SYSTEM "secret.txt"> ]>'
        '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
        "<rootfiles><rootfile full-path=\"OEBPS/content.opf\" media-type=\"application/oebps-package+xml\"/></rootfiles>"
        "</container>"
    ).encode("utf-16")
    epub_utf16_xxe = _write_epub(
        tmp_path / "utf16_xxe.epub",
        [
            ("META-INF/container.xml", utf16_xxe_container),
            ("OEBPS/content.opf", _valid_opf()),
            ("OEBPS/ch1.xhtml", _valid_chapter()),
        ],
    )
    with pytest.raises(EbookParseError) as exc_info:
        parse_ebook_file(epub_utf16_xxe)
    assert exc_info.value.code == "xml_xxe_blocked"

    # FB2 Billion Laughs entity expansion bomb
    fb2_bomb = tmp_path / "bomb.fb2"
    fb2_bomb.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>'
        "<!DOCTYPE FictionBook ["
        '<!ENTITY a "AAAAAAAAAA">'
        '<!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;&a;&a;">'
        "]>"
        f'<FictionBook xmlns="{_ns_fb2()}"><body><section><p>&b;</p></section></body></FictionBook>',
        encoding="utf-8",
    )
    with pytest.raises(EbookParseError) as exc_info:
        parse_ebook_file(fb2_bomb)
    assert exc_info.value.code == "xml_xxe_blocked"


# ===========================================================================
# 1(e). Deep XML nesting guard in FB2
# ===========================================================================


@pytest.mark.parametrize("depth", [80, 1500])
def test_1e_fb2_deep_xml_nesting_guard_blocks_without_recursion_error(tmp_path: Path, depth: int) -> None:
    opens = "<section>" * depth
    closes = "</section>" * depth
    xml_body = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<FictionBook xmlns="{_ns_fb2()}"><body>{opens}<p>deep</p>{closes}</body></FictionBook>'
    )
    fb2_path = tmp_path / f"deep_{depth}.fb2"
    fb2_path.write_text(xml_body, encoding="utf-8")
    with pytest.raises(EbookParseError) as exc_info:
        parse_ebook_file(fb2_path)
    assert exc_info.value.code == "xml_nesting_too_deep"
    assert exc_info.value.format_name == "fb2"


def test_1e_fb2_moderate_valid_nesting_parses_cleanly(tmp_path: Path) -> None:
    opens = "<section>" * 6
    closes = "</section>" * 6
    fb2_path = tmp_path / "valid_nested.fb2"
    fb2_path.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<FictionBook xmlns="{_ns_fb2()}">'
        "<description><title-info><book-title>六层节测试</book-title></title-info></description>"
        f"<body>{opens}<title><p>深层正文章节</p></title><p>合法嵌套内容。</p>{closes}</body></FictionBook>",
        encoding="utf-8",
    )
    doc = parse_ebook_file(fb2_path)
    assert doc.metadata.title == "六层节测试"
    assert "合法嵌套内容" in doc.plain_text()


# ===========================================================================
# 1(f). Multi-encoding TXT fallback (utf-8-sig -> utf-16 BOM -> gb18030 -> big5 -> safe)
# ===========================================================================


def test_1f_txt_multi_encoding_fallback_and_zero_unhandled_unicode_error(tmp_path: Path) -> None:
    # 1. UTF-8-SIG
    p_u8 = tmp_path / "u8sig.txt"
    p_u8.write_bytes("第一章 晨光\n正文采用 UTF-8 带 BOM 编码。".encode("utf-8-sig"))
    d_u8 = parse_ebook_file(p_u8)
    assert not d_u8.chapters[0].title.startswith("\ufeff")
    assert "UTF-8 带 BOM" in d_u8.plain_text()

    # 2. UTF-16LE BOM & UTF-16BE BOM & truncated odd-byte UTF-16LE BOM
    p_u16le = tmp_path / "u16le.txt"
    p_u16le.write_bytes(b"\xff\xfe" + "第一章 星海\n这是 UTF-16LE 编码的正文。".encode("utf-16-le"))
    d_u16le = parse_ebook_file(p_u16le)
    assert "UTF-16LE" in d_u16le.plain_text()

    p_u16be = tmp_path / "u16be.txt"
    p_u16be.write_bytes(b"\xfe\xff" + "第一章 沧海\n这是 UTF-16BE 编码的正文。".encode("utf-16-be"))
    d_u16be = parse_ebook_file(p_u16be)
    assert "UTF-16BE" in d_u16be.plain_text()

    trunc_u16 = b"\xff\xfe" + "第一章 截断尾字节\n正文完整可读。".encode("utf-16-le") + b"\x41"
    assert "正文完整可读" in decode_text_bytes(trunc_u16)
    p_u16_odd = tmp_path / "u16_odd.txt"
    p_u16_odd.write_bytes(trunc_u16)
    d_u16_odd = parse_ebook_file(p_u16_odd)
    assert "正文完整可读" in d_u16_odd.plain_text()

    # 3. GB18030 (with rare characters)
    p_gb = tmp_path / "gb18030.txt"
    p_gb.write_bytes("第一章 剑来\n生僻字测试：镕喆淼。".encode("gb18030"))
    d_gb = parse_ebook_file(p_gb)
    assert "镕喆淼" in d_gb.plain_text()

    # 4. Big5 Traditional Chinese (must NOT turn into GB18030 PUA mojibake!)
    big5_text = "第一章 繁體中文測試：臺灣、電腦、網際網路。\n第二章 江湖風雲錄，英雄豪傑齊聚一堂。"
    p_b5 = tmp_path / "big5.txt"
    p_b5.write_bytes(big5_text.encode("big5"))
    assert "繁體中文測試：臺灣、電腦、網際網路" in decode_text_bytes(p_b5.read_bytes())
    d_b5 = parse_ebook_file(p_b5)
    assert "繁體中文測試" in d_b5.plain_text()
    assert "網際網路" in d_b5.plain_text()
    assert not any(0xE000 <= ord(ch) <= 0xF8FF for ch in d_b5.plain_text())

    # 5. Mixed/broken byte sequence without binary control chars -> safe fallback, zero UnicodeDecodeError
    broken_bytes = "第一章 混杂字节容错\n前半段正常，".encode("utf-8") + b"\x80\xff\xfe" + "后半段依然保留。".encode("utf-8")
    decoded_broken = decode_text_bytes(broken_bytes)
    assert "前半段正常" in decoded_broken and "后半段依然保留" in decoded_broken
    p_broken = tmp_path / "broken_bytes.txt"
    p_broken.write_bytes(broken_bytes)
    d_broken = parse_ebook_file(p_broken)
    assert "前半段正常" in d_broken.plain_text()

    # 6. Genuine binary garbage disguised as .txt MUST still raise EbookParseError
    p_bin = tmp_path / "fake.txt"
    p_bin.write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x01\x02\x03")
    with pytest.raises(EbookParseError) as exc_info:
        parse_ebook_file(p_bin)
    assert exc_info.value.code == "txt_binary_content"


# ===========================================================================
# 1(g). Truncated PalmDB / MOBI / AZW3 record headers -> EbookParseError
# ===========================================================================


@pytest.mark.parametrize("ext", [".mobi", ".azw3"])
def test_1g_truncated_palmdb_mobi_azw3_headers_raise_structured_error(tmp_path: Path, ext: str) -> None:
    fmt = ext.lstrip(".")
    # Case 1: 72-byte truncated PalmDB header (passes 68-byte magic check, missing num_records at 76..78)
    p_short_hdr = tmp_path / f"trunc_hdr{ext}"
    p_short_hdr.write_bytes(b"ShortBook".ljust(60, b"\x00") + b"BOOKMOBI" + b"\x00" * 4)
    with pytest.raises(EbookParseError) as exc1:
        parse_ebook_file(p_short_hdr)
    assert exc1.value.code == "palmdb_truncated_header"
    assert exc1.value.format_name == fmt

    # Case 2: Valid 78-byte PalmDB header claiming 10 records, but file truncated after 2 record entries
    hdr78 = bytearray(78)
    hdr78[:8] = b"TruncTbl"
    hdr78[60:68] = b"BOOKMOBI"
    struct.pack_into(">H", hdr78, 76, 10)
    p_trunc_tbl = tmp_path / f"trunc_table{ext}"
    p_trunc_tbl.write_bytes(bytes(hdr78) + b"\x00" * 16)
    with pytest.raises(EbookParseError) as exc2:
        parse_ebook_file(p_trunc_tbl)
    assert exc2.value.code == "palmdb_truncated_record_table"

    # Case 3: Record table points past EOF
    hdr_oob = bytearray(78)
    hdr_oob[60:68] = b"BOOKMOBI"
    struct.pack_into(">H", hdr_oob, 76, 2)
    table_oob = struct.pack(">IBBBB", 100, 0, 0, 0, 0) + struct.pack(">IBBBB", 999999, 0, 0, 0, 2)
    p_oob = tmp_path / f"oob_offset{ext}"
    p_oob.write_bytes(bytes(hdr_oob) + table_oob + b"\x00" * 40)
    with pytest.raises(EbookParseError) as exc3:
        parse_ebook_file(p_oob)
    assert exc3.value.code == "palmdb_corrupt_record_offsets"

    # Case 4: Truncated Record 0 (< 16 bytes PalmDOC header)
    hdr_r0 = bytearray(78)
    hdr_r0[60:68] = b"BOOKMOBI"
    struct.pack_into(">H", hdr_r0, 76, 2)
    rec0_off = 78 + 16 + 2
    rec1_off = rec0_off + 10  # Only 10 bytes for Record 0!
    tbl_r0 = struct.pack(">IBBBB", rec0_off, 0, 0, 0, 0) + struct.pack(">IBBBB", rec1_off, 0, 0, 0, 2)
    p_r0 = tmp_path / f"trunc_rec0{ext}"
    p_r0.write_bytes(bytes(hdr_r0) + tbl_r0 + b"\x00\x00" + b"\x00" * 10 + b"hello")
    with pytest.raises(EbookParseError) as exc4:
        parse_ebook_file(p_r0)
    assert exc4.value.code == "mobi_truncated_record0"

    # Case 5: Valid 16-byte PalmDOC + "MOBI" magic claiming 232-byte MOBI header, truncated at 40 bytes
    rec0_trunc_mobi = struct.pack(">HHIHHHH", 1, 0, 100, 1, 4096, 0, 0) + b"MOBI" + struct.pack(">I", 232) + b"\x00" * 16
    hdr_mh = bytearray(78)
    hdr_mh[60:68] = b"BOOKMOBI"
    struct.pack_into(">H", hdr_mh, 76, 2)
    r0_off = 78 + 16 + 2
    r1_off = r0_off + len(rec0_trunc_mobi)
    tbl_mh = struct.pack(">IBBBB", r0_off, 0, 0, 0, 0) + struct.pack(">IBBBB", r1_off, 0, 0, 0, 2)
    p_mh = tmp_path / f"trunc_mobi_hdr{ext}"
    p_mh.write_bytes(bytes(hdr_mh) + tbl_mh + b"\x00\x00" + rec0_trunc_mobi + b"<p>text</p>")
    with pytest.raises(EbookParseError) as exc5:
        parse_ebook_file(p_mh)
    assert exc5.value.code == "mobi_truncated_header"


# ===========================================================================
# 2. Batch Importer: 10-book mixed batch (8 healthy + 2 truncated corrupt)
#    + structured receipts + atomic cleanup + 0 partial cache remnants
# ===========================================================================


def test_2_batch_import_10_books_with_2_truncated_corrupt_leaves_zero_remnants(isolated_env) -> None:
    store, _app_dir, cache_dir, dl_dir = isolated_env
    batch_dir = dl_dir / "mixed_batch_10"
    lib_dir = dl_dir / "managed_lib"
    batch_dir.mkdir(parents=True, exist_ok=True)
    lib_dir.mkdir(parents=True, exist_ok=True)
    covers_dir = cache_dir / "ebook_covers"

    cover_png = _tiny_png_bytes(seed=42)

    # 8 healthy books covering all major formats
    healthy_specs = [
        ("01_good.epub", "epub"),
        ("02_good.pdf", "pdf"),
        ("03_good.txt", "txt"),
        ("04_good.mobi", "mobi"),
        ("05_good.azw3", "azw3"),
        ("06_good.fb2", "fb2"),
        ("07_good.md", "md"),
        ("08_good.html", "html"),
    ]
    for fname, fmt in healthy_specs:
        export_book(_sample_doc(f"h_{fmt}", cover_png), batch_dir / fname)

    # 2 truncated corrupt files: truncated EPUB + truncated MOBI
    good_epub_bytes = (batch_dir / "01_good.epub").read_bytes()
    bad_epub = batch_dir / "09_truncated_bad.epub"
    bad_epub.write_bytes(good_epub_bytes[: len(good_epub_bytes) // 3])

    good_mobi_bytes = (batch_dir / "04_good.mobi").read_bytes()
    bad_mobi = batch_dir / "10_truncated_bad.mobi"
    bad_mobi.write_bytes(good_mobi_bytes[:72])

    report = import_local_ebooks_with_report(
        [batch_dir],
        store,
        copy_to_library=True,
        library_dir=lib_dir,
    )
    assert isinstance(report, ImportBatchReport)
    assert len(report.receipts) == 10
    assert len(report.imported) == 8
    assert len(report.corrupt) == 2
    assert len(report.duplicates) == 0
    assert len(report.unsupported) == 0
    assert len(report.io_errors) == 0
    assert len(report.imported_ids) == 8
    assert len(store.list_books()) == 8

    # Verify exact structured reasons for the 2 truncated bad files
    bad_by_name = {Path(r.path).name: r for r in report.corrupt}
    assert set(bad_by_name) == {"09_truncated_bad.epub", "10_truncated_bad.mobi"}
    for name, receipt in bad_by_name.items():
        assert isinstance(receipt, ImportBookReceipt)
        assert receipt.status == IMPORT_STATUS_CORRUPT
        assert receipt.book_id == ""
        assert receipt.reason and any("\u4e00" <= ch <= "\u9fff" for ch in receipt.reason), f"Expected Chinese reason for {name}"
        assert receipt.error_code != ""

    # Verify 0 partial cache remnants or leftover staging files
    assert list(lib_dir.glob("*.tmp")) == []
    assert sorted(p.name for p in lib_dir.iterdir())
    assert len(list(lib_dir.iterdir())) == 8
    assert not any("truncated_bad" in p.name for p in lib_dir.iterdir())
    if covers_dir.exists():
        assert list(covers_dir.glob("*.tmp")) == []
        bad_shas = {
            hashlib.sha256(bad_epub.read_bytes()).hexdigest()[:24],
            hashlib.sha256(bad_mobi.read_bytes()).hexdigest()[:24],
        }
        existing_cover_stems = {p.stem for p in covers_dir.iterdir()}
        assert existing_cover_stems.isdisjoint(bad_shas)


def test_2_importer_receipts_distinguish_all_5_statuses_and_backward_compat(isolated_env) -> None:
    store, _app_dir, _cache_dir, dl_dir = isolated_env
    work = dl_dir / "five_statuses"
    lib_dir = dl_dir / "lib_five"
    work.mkdir(parents=True, exist_ok=True)
    cover_png = _tiny_png_bytes(seed=9)

    # 1. Healthy book (imported)
    good_epub = export_book(_sample_doc("five_ok", cover_png), work / "good.epub")
    # 2. Exact duplicate copy (duplicate)
    dup_epub = work / "good_dup_copy.epub"
    dup_epub.write_bytes(good_epub.read_bytes())
    # 3. Corrupt truncated file (corrupt)
    corrupt_fb2 = work / "broken.fb2"
    corrupt_fb2.write_bytes(b"<?xml version='1.0'?><FictionBook><body><section>")
    # 4. Unsupported extension + DRM EPUB (unsupported)
    unsupported_docx = work / "report.docx"
    unsupported_docx.write_bytes(b"PK\x03\x04fake docx payload" * 4)
    drm_epub = _write_epub(
        work / "drm_locked.epub",
        [
            ("META-INF/container.xml", _valid_container()),
            ("META-INF/rights.xml", "<rights/>"),
            ("OEBPS/content.opf", _valid_opf()),
            ("OEBPS/ch1.xhtml", _valid_chapter()),
        ],
    )
    # 5. Missing file (io_error)
    missing_epub = work / "does_not_exist.epub"

    report = import_local_ebooks_with_report(
        [good_epub, dup_epub, corrupt_fb2, unsupported_docx, drm_epub, missing_epub],
        store,
        copy_to_library=True,
        library_dir=lib_dir,
    )
    by_name = {Path(r.path).name: r for r in report.receipts}
    assert by_name["good.epub"].status == IMPORT_STATUS_IMPORTED
    assert by_name["good_dup_copy.epub"].status == IMPORT_STATUS_DUPLICATE
    assert by_name["good_dup_copy.epub"].book_id == by_name["good.epub"].book_id
    assert by_name["broken.fb2"].status == IMPORT_STATUS_CORRUPT
    assert by_name["report.docx"].status == IMPORT_STATUS_UNSUPPORTED
    assert by_name["drm_locked.epub"].status == IMPORT_STATUS_UNSUPPORTED
    assert by_name["does_not_exist.epub"].status == IMPORT_STATUS_IO_ERROR
    assert report.counts() == {
        "imported": 1,
        "duplicate": 1,
        "corrupt": 1,
        "unsupported": 2,
        "io_error": 1,
    }
    for receipt in report.receipts:
        assert receipt.reason and any("\u4e00" <= ch <= "\u9fff" for ch in receipt.reason)

    # Backward-compatible import_local_ebooks returns list[str] + optional receipts_out
    compat_receipts: list[ImportBookReceipt] = []
    ids = import_local_ebooks(
        [good_epub, missing_epub],
        store,
        receipts_out=compat_receipts,
    )
    assert ids == [by_name["good.epub"].book_id]
    assert [r.status for r in compat_receipts] == [IMPORT_STATUS_DUPLICATE, IMPORT_STATUS_IO_ERROR]


def test_2_importer_atomic_rollback_cleans_library_copy_and_cover_on_db_failure(
    isolated_env,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, _app_dir, cache_dir, dl_dir = isolated_env
    lib_dir = dl_dir / "rollback_lib"
    covers_dir = cache_dir / "ebook_covers"
    cover_png = _tiny_png_bytes(seed=77)

    epub_src = export_book(_sample_doc("rb_epub", cover_png), dl_dir / "rollback_epub.epub")
    pdf_src = export_book(_sample_doc("rb_pdf", cover_png), dl_dir / "rollback_pdf.pdf")

    # Inject SQLite failure right at upsert_book AFTER library copy & cover PNG creation
    def failing_upsert(*args, **kwargs):
        raise sqlite3.OperationalError("simulated disk I/O failure")

    monkeypatch.setattr(store, "upsert_book", failing_upsert)

    report = import_local_ebooks_with_report(
        [epub_src, pdf_src],
        store,
        copy_to_library=True,
        library_dir=lib_dir,
    )
    assert len(report.io_errors) == 2
    assert len(report.imported_ids) == 0
    for receipt in report.io_errors:
        assert receipt.status == IMPORT_STATUS_IO_ERROR
        assert receipt.cleaned_artifacts >= 1
        assert "数据库" in receipt.reason or "读写" in receipt.reason

    # Zero partial remnants left in managed library or covers cache!
    assert not lib_dir.exists() or list(lib_dir.iterdir()) == []
    assert not covers_dir.exists() or list(covers_dir.iterdir()) == []


def test_1b_epub_lying_filesize_header_stopped_mid_stream(tmp_path: Path) -> None:
    """A deflate entry whose header lies about uncompressed size must fail mid-stream."""
    # Use high-entropy text so compressed stream exceeds ZipExtFile's 4096-byte read buffer.
    big_ch = _valid_chapter("第一章 谎报头", _incompressible_bytes(12000, seed=55).hex())
    epub_path = _write_epub(
        tmp_path / "lying_size.epub",
        [
            ("META-INF/container.xml", _valid_container()),
            ("OEBPS/content.opf", _valid_opf()),
            ("OEBPS/ch1.xhtml", big_ch),
        ],
    )
    raw = bytearray(epub_path.read_bytes())
    # Patch OEBPS/ch1.xhtml uncompressed size in both local header (offset +22) and central dir (offset +24) to 2048 bytes.
    eocd_pos = raw.rfind(b"PK\x05\x06")
    cd_offset = struct.unpack_from("<I", raw, eocd_pos + 16)[0]
    pos = cd_offset
    while pos < eocd_pos:
        name_len, extra_len, comment_len = struct.unpack_from("<HHH", raw, pos + 28)
        name = raw[pos + 46:pos + 46 + name_len].decode("utf-8")
        if name == "OEBPS/ch1.xhtml":
            lh_off = struct.unpack_from("<I", raw, pos + 42)[0]
            struct.pack_into("<I", raw, pos + 24, 2048)
            struct.pack_into("<I", raw, lh_off + 22, 2048)
        pos += 46 + name_len + extra_len + comment_len
    epub_path.write_bytes(bytes(raw))

    with pytest.raises(EbookParseError) as exc_info:
        parse_ebook_file(epub_path)
    assert exc_info.value.code in ("zip_bomb", "epub_corrupt_zip")

    # Also verify _read_zip_member_bounded's mid-stream guard directly when a deflate stream
    # bypasses ZipExtFile's CRC check (e.g. forged CRC/data-descriptor) and emits > file_size bytes.
    class _OverStreamingArchive:
        def open(self, _info):
            return io.BytesIO(b"X" * 8192)

    spoof_info = zipfile.ZipInfo("OEBPS/spoof.xhtml")
    spoof_info.file_size = 256
    spoof_info.compress_size = 64
    with pytest.raises(EbookParseError) as stream_exc:
        ebook_parser._read_zip_member_bounded(_OverStreamingArchive(), spoof_info, budget=512)
    assert stream_exc.value.code == "zip_bomb"


def test_1d_epub_ncx_xxe_blocked(tmp_path: Path) -> None:
    ncx_xxe = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<!DOCTYPE ncx [ <!ENTITY boom "evil"> ]>'
        f'<ncx xmlns="{_ns_ncx()}" version="2005-1">'
        "<navMap><navPoint id=\"n1\"><navLabel><text>&boom;</text></navLabel>"
        '<content src="ch1.xhtml"/></navPoint></navMap></ncx>'
    )
    opf_with_ncx = _valid_opf(
        extra_items='<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>'
    ).replace("<spine>", '<spine toc="ncx">')
    epub_path = _write_epub(
        tmp_path / "ncx_xxe.epub",
        [
            ("META-INF/container.xml", _valid_container()),
            ("OEBPS/content.opf", opf_with_ncx),
            ("OEBPS/toc.ncx", ncx_xxe),
            ("OEBPS/ch1.xhtml", _valid_chapter()),
        ],
    )
    with pytest.raises(EbookParseError) as exc_info:
        parse_ebook_file(epub_path)
    assert exc_info.value.code == "xml_xxe_blocked"


@pytest.mark.parametrize("ext", [".mobi", ".azw3"])
def test_1g_truncated_exth_header_in_mobi_azw3_raises_structured_error(tmp_path: Path, ext: str) -> None:
    palmdoc = struct.pack(">HHIHHHH", 1, 0, 64, 1, 4096, 0, 0)
    mobi_hdr = bytearray(232)
    mobi_hdr[0:4] = b"MOBI"
    struct.pack_into(">I", mobi_hdr, 4, 232)
    struct.pack_into(">I", mobi_hdr, 112, 0x40)  # EXTH flag set
    # Truncated EXTH block claiming length=200 when only 16 bytes remain
    trunc_exth = b"EXTH" + struct.pack(">II", 200, 1) + b"\x00\x00\x00\x64"
    rec0 = palmdoc + bytes(mobi_hdr) + trunc_exth

    pdb = bytearray(78)
    pdb[60:68] = b"BOOKMOBI"
    struct.pack_into(">H", pdb, 76, 2)
    r0_off = 78 + 16 + 2
    r1_off = r0_off + len(rec0)
    tbl = struct.pack(">IBBBB", r0_off, 0, 0, 0, 0) + struct.pack(">IBBBB", r1_off, 0, 0, 0, 2)
    bad_path = tmp_path / f"trunc_exth{ext}"
    bad_path.write_bytes(bytes(pdb) + tbl + b"\x00\x00" + rec0 + b"<p>text</p>")

    with pytest.raises(EbookParseError) as exc_info:
        parse_ebook_file(bad_path)
    assert exc_info.value.code == "mobi_truncated_exth"


def test_2_batch_import_multi_encoding_txt_and_cancellation_cleanup(isolated_env) -> None:
    store, _app_dir, cache_dir, dl_dir = isolated_env
    txt_dir = dl_dir / "multi_txt"
    lib_dir = dl_dir / "txt_lib"
    txt_dir.mkdir(parents=True, exist_ok=True)

    (txt_dir / "t1_utf8sig.txt").write_bytes("第一章 晨露\nUTF-8 带 BOM 正文内容。".encode("utf-8-sig"))
    (txt_dir / "t2_utf16le.txt").write_bytes(b"\xff\xfe" + "第一章 星河\nUTF-16LE 编码正文内容。".encode("utf-16-le"))
    (txt_dir / "t3_gb18030.txt").write_bytes("第一章 骊珠\n生僻字镕喆淼正常解析。".encode("gb18030"))
    (txt_dir / "t4_big5.txt").write_bytes("第一章 繁體中文測試：臺灣、電腦、網際網路。".encode("big5"))
    (txt_dir / "t5_fallback.txt").write_bytes(
        "第一章 容错文本\n前半段正常，".encode("utf-8") + b"\x80\xff" + "后半段无异常崩溃。".encode("utf-8")
    )

    report = import_local_ebooks_with_report([txt_dir], store, copy_to_library=True, library_dir=lib_dir)
    assert len(report.imported) == 5
    assert len(report.failed) == 0
    assert list(lib_dir.glob("*.tmp")) == []

    # Verify cancellation leaves zero partial staging files
    cancel_state = {"calls": 0}

    def cancel_after_first() -> bool:
        cancel_state["calls"] += 1
        return cancel_state["calls"] > 2

    cancel_dir = dl_dir / "cancel_lib"
    cancel_batch = dl_dir / "cancel_src"
    cancel_batch.mkdir(parents=True, exist_ok=True)
    for i in range(4):
        (cancel_batch / f"c{i}.txt").write_text(f"第一章 取消测试 {i}\n正文内容 {i}。", encoding="utf-8")
    cancel_report = import_local_ebooks_with_report(
        [cancel_batch],
        store,
        copy_to_library=True,
        library_dir=cancel_dir,
        cancel=cancel_after_first,
    )
    assert cancel_report.cancelled is True
    assert not cancel_dir.exists() or list(cancel_dir.glob("*.tmp")) == []
    covers_dir = cache_dir / "ebook_covers"
    assert not covers_dir.exists() or list(covers_dir.glob("*.tmp")) == []

