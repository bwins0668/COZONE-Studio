"""Font-obfuscation metadata is accepted without decoding or altering any bytes."""
from __future__ import annotations

from collections import namedtuple
import hashlib
import io
import zipfile

import pytest

from cozone.core import ebook_validation as V
from tests.test_v028_ebook_validation import CHAPTER, PACKAGE, epub_bytes, saved

IDPF = "http://www.idpf.org/2008/embedding"
ADOBE = "http://ns.adobe.com/pdf/enc#RC"
FONT_PATH = "OEBPS/fonts/owned.otf"
FONT = bytes(range(256)) * 8  # Opaque already-obfuscated synthetic bytes, never decoded.
Entry = namedtuple("Entry", "algorithm uri", defaults=(IDPF, FONT_PATH))


def encryption(entries=None):
    entries = (Entry(),) if entries is None else entries
    body = '<encryption xmlns="urn:oasis:names:tc:opendocument:xmlns:container" '
    body += 'xmlns:enc="http://www.w3.org/2001/04/xmlenc#">'
    for entry in entries:
        body += (f'<enc:EncryptedData><enc:EncryptionMethod Algorithm="{entry.algorithm}"/>'
                 f'<enc:CipherData><enc:CipherReference URI="{entry.uri}"/>'
                 '</enc:CipherData></enc:EncryptedData>')
    return (body + '</encryption>').encode()


def font_book(*, descriptor=None, font_path=FONT_PATH, mime="font/otf", package=None, extra=()):
    manifest_item = (f'<item id="owned-font" href="{font_path.removeprefix("OEBPS/")}" '
                     f'media-type="{mime}"/>').encode()
    opf = PACKAGE.replace(b"</manifest>", manifest_item + b"</manifest>") if package is None else package
    return epub_bytes(changes={"OEBPS/content.opf": opf, font_path: FONT,
                               "META-INF/encryption.xml": descriptor if descriptor is not None else encryption()},
                      extra=extra)


@pytest.mark.parametrize("algorithm", [IDPF, ADOBE])
@pytest.mark.parametrize("mime", ["font/otf", "font/ttf", "font/woff", "font/woff2", "application/font-sfnt",
                                 "application/vnd.ms-opentype", "application/font-woff"])
def test_recognised_font_metadata_preserves_complete_archive_and_font_bytes(tmp_path, algorithm, mime):
    raw = font_book(descriptor=encryption((Entry(algorithm, FONT_PATH),)), mime=mime)
    path = saved(tmp_path, raw)
    before = hashlib.sha256(raw).hexdigest()
    assert V.validate_ebook_file(path, "epub") == ".epub"
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before
    with zipfile.ZipFile(path) as archive:
        assert archive.read(FONT_PATH) == FONT
        assert archive.read("OEBPS/chapter.xhtml") == CHAPTER
    assert list(tmp_path.iterdir()) == [path]


def test_relative_percent_encoded_font_reference_is_resolved_inside_container(tmp_path):
    raw = font_book(descriptor=encryption((Entry(IDPF, "OEBPS/fonts/owned%20font.otf"),)),
                    font_path="OEBPS/fonts/owned font.otf")
    assert V.validate_ebook_file(saved(tmp_path, raw), "epub") == ".epub"


@pytest.mark.parametrize("algorithm", ["http://www.w3.org/2001/04/xmlenc#aes256-cbc",
                                      "http://ns.adobe.com/adept", "unknown", "", IDPF + " "])
def test_unknown_or_content_encryption_algorithms_stay_blocked(tmp_path, algorithm):
    with pytest.raises(ValueError, match="仅支持标准字体混淆"):
        V.validate_ebook_file(saved(tmp_path, font_book(descriptor=encryption((Entry(algorithm, FONT_PATH),)))), "epub")


@pytest.mark.parametrize("uri", ["https://example.invalid/font.otf", "//example.invalid/font.otf",
                                "file:///C:/private.otf", "../font.otf", "%2e%2e/private.otf",
                                "OEBPS/fonts/absent.otf", "OEBPS/chapter.xhtml", "META-INF/container.xml",
                                "OEBPS/fonts/owned.otf?token=fixture", "OEBPS/fonts/owned.otf#fragment"])
def test_obfuscation_cannot_authorise_external_missing_nonfont_or_ambiguous_targets(tmp_path, uri):
    with pytest.raises(ValueError):
        V.validate_ebook_file(saved(tmp_path, font_book(descriptor=encryption((Entry(IDPF, uri),)))), "epub")


@pytest.mark.parametrize("mime", ["application/xhtml+xml", "image/png", "application/octet-stream",
                                 "application/x-font-ttf", "font/unknown"])
def test_only_manifest_font_core_media_types_are_recognised(tmp_path, mime):
    with pytest.raises(ValueError, match="实际清单字体"):
        V.validate_ebook_file(saved(tmp_path, font_book(mime=mime)), "epub")


@pytest.mark.parametrize("entries", [
    (Entry(), Entry()),
    (Entry(), Entry(ADOBE, "OEBPS/fonts/owned%2eotf")),
    (Entry(), Entry("http://www.w3.org/2001/04/xmlenc#aes128-cbc", "OEBPS/chapter.xhtml")),
])
def test_duplicate_alias_or_mixed_real_encryption_is_rejected(tmp_path, entries):
    with pytest.raises(ValueError):
        V.validate_ebook_file(saved(tmp_path, font_book(descriptor=encryption(entries))), "epub")


@pytest.mark.parametrize("change", [
    lambda xml: xml.replace(b"<enc:CipherData>", b"<enc:KeyInfo/><enc:CipherData>"),
    lambda xml: xml.replace(b"<enc:CipherReference", b"<enc:CipherValue"),
    lambda xml: xml.replace(b'URI="OEBPS/fonts/owned.otf"/>',
                           b'URI="OEBPS/fonts/owned.otf"><enc:Transforms/></enc:CipherReference>'),
    lambda xml: xml.replace(b'<enc:EncryptedData>', b'<enc:EncryptedData xml:base="https://example.invalid/">'),
    lambda xml: xml.replace(b'<enc:CipherData>', b'<enc:CipherData xml:base="https://example.invalid/">'),
    lambda xml: xml.replace(b'<enc:CipherReference URI=',
                           b'<enc:CipherReference xml:base="https://example.invalid/" URI='),
    lambda xml: xml.replace(b'<enc:EncryptedData>', b'garbage<enc:EncryptedData>'),
    lambda xml: xml.replace(b'</enc:EncryptedData>', b'</enc:EncryptedData><enc:Unknown/>'),
    lambda xml: b'<!DOCTYPE encryption [<!ENTITY a "bad">]>' + xml,
])
def test_extra_keys_transforms_bases_markup_and_entities_are_not_ignored(tmp_path, change):
    with pytest.raises(ValueError):
        V.validate_ebook_file(saved(tmp_path, font_book(descriptor=change(encryption()))), "epub")


def test_authorisation_rights_remain_rejected_even_with_known_font_algorithm(tmp_path):
    with pytest.raises(ValueError, match="授权"):
        V.validate_ebook_file(saved(tmp_path, font_book(extra=(("META-INF/rights.xml", b"<rights/>"),))), "epub")


def test_empty_font_is_not_an_actual_font_payload(tmp_path):
    raw = font_book()
    source = io.BytesIO(raw)
    target = io.BytesIO()
    with zipfile.ZipFile(source) as before, zipfile.ZipFile(target, "w") as after:
        for info in before.infolist():
            body = b"" if info.filename == FONT_PATH else before.read(info)
            after.writestr(info, body)
    with pytest.raises(ValueError, match="实际清单字体"):
        V.validate_ebook_file(saved(tmp_path, target.getvalue()), "epub")


def test_manifest_font_cannot_also_be_a_spine_document(tmp_path):
    opf = PACKAGE.replace(b'href="chapter.xhtml" media-type="application/xhtml+xml"',
                          b'href="fonts/owned.otf" media-type="font/otf"')
    with pytest.raises(ValueError, match="实际清单字体"):
        V.validate_ebook_file(saved(tmp_path, font_book(package=opf)), "epub")


def test_manifest_nonfont_alias_prevents_font_classification(tmp_path):
    manifest = (b'<item id="owned-font" href="fonts/owned.otf" media-type="font/otf"/>'
                b'<item id="not-font" href="fonts/owned.otf" media-type="application/xhtml+xml"/>')
    opf = PACKAGE.replace(b"</manifest>", manifest + b"</manifest>")
    with pytest.raises(ValueError, match="实际清单字体"):
        V.validate_ebook_file(saved(tmp_path, font_book(package=opf)), "epub")


def test_obfuscation_description_retains_xml_budgets_and_cancellation(tmp_path, monkeypatch):
    raw = font_book(descriptor=encryption((Entry(),) * 100))
    monkeypatch.setattr(V, "MAX_XML_NODES", 50)
    with pytest.raises(ValueError):
        V.validate_ebook_file(saved(tmp_path, raw), "epub")
    with pytest.raises(ValueError, match="取消"):
        V.validate_ebook_file(tmp_path / "absent", "epub", cancel=lambda: True)
