"""Owned synthetic books exercise structural checks and bounded refusal paths."""
from __future__ import annotations

import io
from pathlib import Path
import stat
import struct
import warnings
import zipfile

import pytest

from cozone.core import ebook_validation as V


def pdf_bytes():
    objects = [
        b"<</Type /Catalog /Pages 2 0 R>>",
        b"<</Type /Pages /Kids [3 0 R] /Count 1>>",
        b"<</Type /Page /Parent 2 0 R /MediaBox [0 0 300 300] /Contents 4 0 R>>",
        b"<</Length 0>>\nstream\n\nendstream",
    ]
    body = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for number, value in enumerate(objects, 1):
        offsets.append(len(body))
        body.extend(str(number).encode() + b" 0 obj\n" + value + b"\nendobj\n")
    xref = len(body)
    body.extend(b"xref\n0 5\n0000000000 65535 f \n")
    for offset in offsets:
        body.extend(f"{offset:010d} 00000 n \n".encode())
    body.extend(b"trailer\n<</Size 5 /Root 1 0 R>>\nstartxref\n" + str(xref).encode() + b"\n%%EOF\n")
    return bytes(body)


CONTAINER = b'''<?xml version="1.0" encoding="UTF-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>
</container>'''
PACKAGE = b'''<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="bookid" version="3.0">
<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
<dc:identifier id="bookid">urn:synthetic:book</dc:identifier><dc:title>Synthetic title</dc:title>
<dc:language>en</dc:language></metadata><manifest>
<item id="chapter" href="chapter.xhtml" media-type="application/xhtml+xml"/></manifest>
<spine><itemref idref="chapter"/></spine></package>'''
CHAPTER = (b'<html xmlns="http://www.w3.org/1999/xhtml"><head><title>Owned</title></head>'
           b'<body>Synthetic chapter</body></html>')


def epub_bytes(*, changes=None, extra=(), first_mime=True, mime_compression=zipfile.ZIP_STORED,
               mime_extra=b"", stored=False):
    entries = {
        "META-INF/container.xml": CONTAINER,
        "OEBPS/content.opf": PACKAGE,
        "OEBPS/chapter.xhtml": CHAPTER,
    }
    for name, value in (changes or {}).items():
        if value is None:
            entries.pop(name, None)
        else:
            entries[name] = value
    target = io.BytesIO()
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_STORED if stored else zipfile.ZIP_DEFLATED) as archive:
        info = zipfile.ZipInfo("mimetype")
        info.compress_type = mime_compression
        info.extra = mime_extra
        if first_mime:
            archive.writestr(info, b"application/epub+zip")
        for name, body in entries.items():
            archive.writestr(name, body)
        if not first_mime:
            archive.writestr(info, b"application/epub+zip")
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            for name, body in extra:
                # Preserve malformed raw names rather than letting Windows'
                # ZipInfo constructor silently canonicalize backslashes/NULs.
                entry = zipfile.ZipInfo(name) if isinstance(name, str) else name
                if isinstance(name, str):
                    entry.filename = name
                    entry.compress_type = archive.compression
                archive.writestr(entry, body)
    return target.getvalue()


def saved(tmp_path: Path, raw: bytes, name="download.part"):
    path = tmp_path / name
    path.write_bytes(raw)
    return path


@pytest.mark.parametrize("name", ["pdf", ".pdf", "PDF", ".PDF"])
def test_real_synthetic_pdf_uses_content_not_filename(tmp_path, name):
    path = saved(tmp_path, pdf_bytes(), "unknown.part")
    before = path.read_bytes()
    assert V.validate_ebook_file(path, name) == ".pdf"
    assert path.read_bytes() == before
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("name", ["epub", ".epub", "EPUB", ".EPUB"])
def test_real_synthetic_epub_uses_container_and_package_without_extraction(tmp_path, name):
    path = saved(tmp_path, epub_bytes())
    before = path.read_bytes()
    assert V.validate_ebook_file(path, name) == ".epub"
    assert path.read_bytes() == before
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("format", ["fb2", "rtf", "zip", "", "....pdf", " pdf", None, 1])
def test_unsupported_formats_do_not_receive_a_suffix_only_pass(tmp_path, format):
    with pytest.raises(ValueError, match="PDF／EPUB"):
        V.validate_ebook_file(saved(tmp_path, pdf_bytes()), format)


def _palm_bytes():
    return b"Fixture Book".ljust(60, bytes(1)) + b"BOOKMOBI" + bytes(128)


@pytest.mark.parametrize("format,magic", [("mobi", _palm_bytes()), ("azw3", _palm_bytes()),
                                           ("djvu", b"AT&TFORM" + (24).to_bytes(4, "big") + b"DJVU" + bytes(16))])
def test_new_kindle_and_djvu_formats_use_structural_headers(tmp_path, format, magic):
    assert V.validate_ebook_file(saved(tmp_path, magic), format) == "." + format


def test_new_formats_reject_html_login_pages(tmp_path):
    for format in ("mobi", "azw3", "djvu"):
        with pytest.raises(ValueError, match="识别"):
            V.validate_ebook_file(saved(tmp_path, b"<html>login</html>" * 5), format)


@pytest.mark.parametrize("raw", [
    b"<html>login</html>" * 5,
    b"%PDF-1.7\n1 0 obj\n<</Type/Catalog>>\nendobj\n%%EOF\n",
    pdf_bytes().replace(b"%%EOF", b"broken"),
    pdf_bytes().replace(b"/Root", b"/Nope"),
    pdf_bytes().replace(b"startxref\n", b"startxref\n99999999"),
    pdf_bytes().replace(b"xref\n0 5", b"nope\n0 5"),
    b"prefix" + pdf_bytes(),
])
def test_pdf_rejects_html_magic_only_truncation_or_broken_xref(tmp_path, raw):
    with pytest.raises(ValueError):
        V.validate_ebook_file(saved(tmp_path, raw), "pdf")


def test_pdf_cross_reference_stream_header_is_supported(tmp_path):
    prefix = b"%PDF-1.7\n1 0 obj\n<</Type /Catalog>>\nendobj\n"
    offset = len(prefix)
    raw = prefix + b"2 0 obj\n<</Type /XRef /Root 1 0 R /Length 0>>\nstream\n\nendstream\nendobj\n"
    raw += b"startxref\n" + str(offset).encode() + b"\n%%EOF\n"
    assert V.validate_ebook_file(saved(tmp_path, raw), "pdf") == ".pdf"


def test_pdf_incremental_root_reference_can_be_in_previous_section(tmp_path):
    initial = pdf_bytes()
    old_offset = int(initial.split(b"startxref\n")[1].splitlines()[0])
    # Push the old root outside the last section's bounded lookahead/tail.
    pad = b"% synthetic incremental padding\n" * 2500
    offset = len(initial) + len(pad)
    raw = initial + pad + b"xref\n0 1\n0000000000 65535 f \ntrailer\n<</Size 5 /Prev "
    raw += str(old_offset).encode() + b">>\nstartxref\n" + str(offset).encode() + b"\n%%EOF\n"
    assert V.validate_ebook_file(saved(tmp_path, raw), "pdf") == ".pdf"


@pytest.mark.parametrize("changes", [
    {"META-INF/container.xml": None},
    {"OEBPS/content.opf": None},
    {"OEBPS/chapter.xhtml": None},
    {"META-INF/container.xml": CONTAINER.replace(b"OEBPS/content.opf", b"../escape.opf")},
    {"META-INF/container.xml": CONTAINER.replace(b"OEBPS/content.opf", b"file:///C:/private.opf")},
    {"META-INF/container.xml": CONTAINER.replace(b"OEBPS/content.opf", b"https://example.invalid/a.opf")},
    {"META-INF/container.xml": CONTAINER.replace(b"full-path", b"missing-path")},
    {"META-INF/container.xml": b"<html>login</html>"},
    {"OEBPS/content.opf": b"<html>login</html>"},
    {"OEBPS/content.opf": PACKAGE.replace(b'idref="chapter"', b'idref="missing"')},
    {"OEBPS/content.opf": PACKAGE.replace(b'href="chapter.xhtml"', b'href="../../../private.xhtml"')},
    {"OEBPS/content.opf": PACKAGE.replace(b'href="chapter.xhtml"', b'href="https://example.invalid/remote.xhtml"')},
    {"OEBPS/content.opf": PACKAGE.replace(b'href="chapter.xhtml"', b'href="chapter%2Z.xhtml"')},
])
def test_epub_requires_real_container_package_metadata_and_spine(tmp_path, changes):
    with pytest.raises(ValueError):
        V.validate_ebook_file(saved(tmp_path, epub_bytes(changes=changes)), "epub")


@pytest.mark.parametrize("changes", [
    {"OEBPS/content.opf": PACKAGE.replace(b"<dc:title>Synthetic title</dc:title>", b"")},
    {"OEBPS/content.opf": PACKAGE.replace(b'id="bookid"', b'id="other"')},
])
def test_epub_with_incomplete_bibliographic_metadata_is_still_a_readable_book(tmp_path, changes):
    assert V.validate_ebook_file(saved(tmp_path, epub_bytes(changes=changes)), "epub") == ".epub"


@pytest.mark.parametrize("first,compression,extra", [
    (False, zipfile.ZIP_STORED, b""),
    (True, zipfile.ZIP_DEFLATED, b""),
    (True, zipfile.ZIP_STORED, b"\x99\x99\0\0"),
])
def test_epub_mimetype_must_be_first_stored_and_have_no_extra(tmp_path, first, compression, extra):
    with pytest.raises(ValueError):
        V.validate_ebook_file(saved(tmp_path, epub_bytes(first_mime=first, mime_compression=compression,
                                                      mime_extra=extra)), "epub")


@pytest.mark.parametrize("name", ["../escape.bin", "/absolute.bin", "a\\b.bin", "a/./b.bin", "C:/private.bin",
                                   "OEBPS/chapter.xhtml", "oebps/other.xhtml", "META-INF/encryption.xml",
                                   "META-INF/rights.xml"])
def test_epub_rejects_traversal_duplicates_case_conflicts_and_protection(tmp_path, name):
    with pytest.raises(ValueError):
        V.validate_ebook_file(saved(tmp_path, epub_bytes(extra=((name, b"owned"),))), "epub")


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16", "utf-32"])
def test_epub_dtd_entity_is_refused_before_parser_including_wide_encodings(tmp_path, encoding):
    xml = '<!DOCTYPE container [<!ENTITY e "bad">]><container>&e;</container>'.encode(encoding)
    with pytest.raises(ValueError, match="DTD"):
        V.validate_ebook_file(saved(tmp_path, epub_bytes(changes={"META-INF/container.xml": xml})), "epub")


def test_epub_accepts_safe_percent_encoded_local_paths(tmp_path):
    body = epub_bytes(changes={
        "OEBPS/content.opf": PACKAGE.replace(b"chapter.xhtml", b"chapter%20one.xhtml"),
        "OEBPS/chapter.xhtml": None, "OEBPS/chapter one.xhtml": CHAPTER,
    })
    assert V.validate_ebook_file(saved(tmp_path, body), "epub") == ".epub"


def test_epub_corrupt_member_crc_is_read_and_refused(tmp_path):
    raw = epub_bytes(stored=True)
    assert b"Synthetic chapter" in raw
    raw = raw.replace(b"Synthetic chapter", b"Synthetic corrupt")
    with pytest.raises(ValueError, match="校验和"):
        V.validate_ebook_file(saved(tmp_path, raw), "epub")


def test_epub_compression_bomb_is_refused_before_inflation(tmp_path):
    with pytest.raises(ValueError, match="比例"):
        V.validate_ebook_file(saved(tmp_path, epub_bytes(extra=(("bomb.bin", b"a" * 1000000),))), "epub")


def test_epub_raw_nul_name_cannot_masquerade_as_a_valid_manifest_member(tmp_path):
    raw = epub_bytes(changes={"OEBPS/chapter.xhtml": None},
                     extra=(("OEBPS/chapter.xhtml\0hidden", CHAPTER),))
    assert b"OEBPS/chapter.xhtml\0hidden" in raw
    with pytest.raises(ValueError, match="原始成员名"):
        V.validate_ebook_file(saved(tmp_path, raw), "epub")


def test_epub_symlink_member_is_refused_without_following_it(tmp_path):
    entry = zipfile.ZipInfo("linked.xhtml")
    entry.create_system = 3
    entry.external_attr = (stat.S_IFLNK | 0o777) << 16
    with pytest.raises(ValueError, match="链接"):
        V.validate_ebook_file(saved(tmp_path, epub_bytes(extra=((entry, b"../../private"),))), "epub")


@pytest.mark.parametrize("mutation", ["encrypted", "method", "zip64", "disk", "trailing"])
def test_epub_archive_header_constraints_are_checked_before_member_reads(tmp_path, mutation):
    raw = bytearray(epub_bytes())
    central = raw.find(b"PK\x01\x02")
    eocd = raw.rfind(b"PK\x05\x06")
    if mutation == "encrypted":
        struct.pack_into("<H", raw, 6, 1)
        struct.pack_into("<H", raw, central + 8, 1)
    elif mutation == "method":
        struct.pack_into("<H", raw, 8, 12)
        struct.pack_into("<H", raw, central + 10, 12)
    elif mutation == "zip64":
        struct.pack_into("<HH", raw, eocd + 8, 65535, 65535)
    elif mutation == "disk":
        struct.pack_into("<H", raw, eocd + 4, 1)
    else:
        raw.extend(b"unexpected suffix")
    with pytest.raises(ValueError):
        V.validate_ebook_file(saved(tmp_path, raw), "epub")


@pytest.mark.parametrize("constant,value", [("MAX_ENTRIES", 2), ("MAX_DIRECTORY_BYTES", 32),
                                           ("MAX_EXPANDED_BYTES", 64), ("MAX_MEMBER_BYTES", 64),
                                           ("MAX_XML_BYTES", 64), ("MAX_XML_DEPTH", 2),
                                           ("MAX_XML_NODES", 2)])
def test_epub_each_budget_is_enforced(tmp_path, monkeypatch, constant, value):
    monkeypatch.setattr(V, constant, value)
    with pytest.raises(ValueError):
        V.validate_ebook_file(saved(tmp_path, epub_bytes()), "epub")


def test_epub_directory_declared_count_mismatch_is_refused(tmp_path):
    raw = bytearray(epub_bytes())
    at = raw.rfind(b"PK\x05\x06")
    struct.pack_into("<HH", raw, at + 8, 5, 5)
    with pytest.raises(ValueError, match="成员数"):
        V.validate_ebook_file(saved(tmp_path, raw), "epub")


def test_epub_real_central_count_is_checked_before_allocating_zipinfo(tmp_path, monkeypatch):
    raw = bytearray(epub_bytes())
    at = raw.rfind(b"PK\x05\x06")
    struct.pack_into("<HH", raw, at + 8, 1, 1)
    monkeypatch.setattr(V, "MAX_ENTRIES", 2)
    monkeypatch.setattr(V.zipfile, "ZipFile", lambda *_: pytest.fail("must refuse before ZipInfo allocation"))
    with pytest.raises(ValueError, match="实际成员数"):
        V.validate_ebook_file(saved(tmp_path, raw), "epub")


def test_epub_empty_directory_local_header_is_also_checked(tmp_path):
    raw = bytearray(epub_bytes(extra=(("OEBPS/", b""),)))
    assert V.validate_ebook_file(saved(tmp_path, raw), "epub") == ".epub"
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        offset = archive.getinfo("OEBPS/").header_offset
    raw[offset + 30] ^= 1
    with pytest.raises(ValueError, match="ZIP 结构"):
        V.validate_ebook_file(saved(tmp_path, raw, "corrupt.part"), "epub")


def test_epub_directory_payload_cannot_be_skipped_by_crc_checks(tmp_path):
    with pytest.raises(ValueError, match="目录成员不为空"):
        V.validate_ebook_file(saved(tmp_path, epub_bytes(extra=(("OEBPS/", b"hidden payload"),))), "epub")


def test_epub_local_mimetype_extra_is_refused_when_central_extra_is_empty(tmp_path):
    raw = bytearray(epub_bytes(mime_extra=b"\x99\x99\0\0"))
    central = raw.find(b"PK\x01\x02")
    name_len, extra_len = struct.unpack_from("<HH", raw, central + 28)
    assert extra_len == 4
    start = central + 46 + name_len
    del raw[start:start + extra_len]
    struct.pack_into("<H", raw, central + 30, 0)
    eocd = raw.rfind(b"PK\x05\x06")
    length = struct.unpack_from("<L", raw, eocd + 12)[0]
    struct.pack_into("<L", raw, eocd + 12, length - extra_len)
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        assert archive.getinfo("mimetype").extra == b""
        assert archive.read("mimetype") == b"application/epub+zip"
    with pytest.raises(ValueError, match="mimetype"):
        V.validate_ebook_file(saved(tmp_path, raw), "epub")


@pytest.mark.parametrize("format,raw", [("pdf", pdf_bytes()), ("epub", epub_bytes())])
def test_cancellation_does_not_modify_or_publish_payload(tmp_path, format, raw):
    path = saved(tmp_path, raw)
    with pytest.raises(ValueError, match="取消"):
        V.validate_ebook_file(path, format, cancel=lambda: True)
    assert path.read_bytes() == raw
    assert list(tmp_path.iterdir()) == [path]


def test_local_io_errors_remain_local_and_file_budget_is_checked(tmp_path, monkeypatch):
    with pytest.raises(OSError):
        V.validate_ebook_file(tmp_path / "missing.part", "epub")
    path = saved(tmp_path, pdf_bytes())
    monkeypatch.setattr(V, "MAX_PDF_FILE_BYTES", len(pdf_bytes()) - 1)
    with pytest.raises(ValueError, match="大小预算"):
        V.validate_ebook_file(path, "pdf")
