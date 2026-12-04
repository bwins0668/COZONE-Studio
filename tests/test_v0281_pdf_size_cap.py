"""Native sparse PDFs prove the larger ceiling without allocating/reading a GB."""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
from pathlib import Path
import stat

import pytest

from cozone.core import ebook_validation as V
from tests.test_v028_ebook_validation import pdf_bytes

MIB = 1024 * 1024
PDF_CAP = 1024 * MIB
EPUB_CAP = 512 * MIB


def _set_sparse(stream):
    if os.name != "nt":
        return
    import msvcrt

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.DeviceIoControl.argtypes = (ctypes.c_void_p, ctypes.c_ulong, ctypes.c_void_p, ctypes.c_ulong,
                                      ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong), ctypes.c_void_p)
    kernel.DeviceIoControl.restype = ctypes.c_int
    returned = ctypes.c_ulong()
    if not kernel.DeviceIoControl(msvcrt.get_osfhandle(stream.fileno()), 0x900C4,
                                  None, 0, None, 0, ctypes.byref(returned), None):
        raise ctypes.WinError(ctypes.get_last_error())


def _allocated_size(path):
    info = path.stat()
    if os.name != "nt":
        return info.st_blocks * 512
    assert info.st_file_attributes & getattr(stat, "FILE_ATTRIBUTE_SPARSE_FILE", 0x200)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetCompressedFileSizeW.argtypes = (ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_ulong))
    kernel.GetCompressedFileSizeW.restype = ctypes.c_ulong
    high = ctypes.c_ulong()
    ctypes.set_last_error(0)
    low = kernel.GetCompressedFileSizeW(str(path), ctypes.byref(high))
    if low == 0xFFFFFFFF and ctypes.get_last_error():
        raise ctypes.WinError(ctypes.get_last_error())
    return low | (high.value << 32)


def _incremental_section(offset, previous):
    return (b"xref\n0 1\n0000000000 65535 f \ntrailer\n<</Size 5 /Prev " + str(previous).encode()
            + b">>\nstartxref\n" + str(offset).encode() + b"\n%%EOF\n")


def _sparse_pdf(path, size, *, previous_sections=0):
    """Build an owned structural PDF, with only header/xrefs physically written."""
    original = pdf_bytes()
    old_xref = int(original.rsplit(b"startxref\n", 1)[1].splitlines()[0])
    with path.open("x+b") as stream:
        _set_sparse(stream)
        if previous_sections:
            stream.write(original)
            previous = old_xref
            for index in range(previous_sections - 1):
                offset = (index + 1) * 128 * 1024
                stream.seek(offset)
                stream.write(_incremental_section(offset, previous))
                previous = offset
            suffix_start = size - 256
            for _ in range(5):
                suffix = _incremental_section(suffix_start, previous)
                position = size - len(suffix)
                if position == suffix_start:
                    break
                suffix_start = position
        else:
            stream.write(original[:old_xref])
            fixed = original[old_xref:].split(b"startxref\n", 1)[0]
            suffix_start = size - 256
            for _ in range(5):
                suffix = fixed + b"startxref\n" + str(suffix_start).encode() + b"\n%%EOF\n"
                position = size - len(suffix)
                if position == suffix_start:
                    break
                suffix_start = position
        assert suffix_start > len(original)
        stream.seek(suffix_start)
        stream.write(suffix)
        stream.truncate(size)
        stream.flush()
    assert path.stat().st_size == size
    allocated = _allocated_size(path)
    assert allocated <= 4 * MIB, "the native large fixture must actually remain sparse"
    return dict(logical_bytes=size, allocated_bytes=allocated, sparse=True,
                header_sha256=hashlib.sha256(original[:old_xref]).hexdigest(),
                tail_sha256=hashlib.sha256(suffix).hexdigest(), previous_sections=previous_sections)


class _ReadSpy:
    def __init__(self, stream, reads):
        self.stream, self.reads = stream, reads

    def read(self, count=-1):
        assert 0 <= count <= 65536, "PDF verification must never read a whole large file"
        raw = self.stream.read(count)
        self.reads.append(dict(requested=count, returned=len(raw)))
        return raw

    def __getattr__(self, name):
        return getattr(self.stream, name)

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.stream.close()


def _observe_reads(monkeypatch, path):
    real_open = Path.open
    reads, opened = [], []

    def wrapped(current, *args, **kwargs):
        stream = real_open(current, *args, **kwargs)
        if current == path and (args[0] if args else kwargs.get("mode", "r")) == "rb":
            opened.append(str(current))
            return _ReadSpy(stream, reads)
        return stream

    monkeypatch.setattr(Path, "open", wrapped)
    return reads, opened


def _record(request, name, observed):
    parent = request.config.getoption("og_evidence_dir", default=None)
    if parent is None:
        return
    folder = Path(parent).parent / "pdf-size-cap"
    folder.mkdir(exist_ok=True)
    result = dict(schema="omnigrab.v0281.native-sparse-pdf-case.v1", nodeid=request.node.nodeid,
                  operating_system=os.name, no_public_download=True, **observed)
    with (folder / (name + ".json")).open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(result, stream, ensure_ascii=False, indent=2)
        stream.write("\n")


@pytest.mark.parametrize("format", ["pdf", ".pdf", "PDF", ".PDF"])
def test_public_pdf_limit_is_one_gib_for_existing_format_spellings(format):
    assert V.ebook_file_size_limit(format) == PDF_CAP


@pytest.mark.parametrize("format", ["epub", ".epub", "EPUB", ".EPUB"])
def test_epub_file_ceiling_remains_512_mib(format):
    assert V.ebook_file_size_limit(format) == EPUB_CAP


@pytest.mark.parametrize("format", [None, 1, True, {}, "fb2", "rtf", "pdf ", "...pdf", "application/pdf", ""])
def test_unsupported_format_is_refused_before_filesystem_or_cancel(format):
    class NoFilesystem:
        def __fspath__(self):
            pytest.fail("unsupported format reached filesystem")

    with pytest.raises(ValueError, match="PDF／EPUB"):
        V.ebook_file_size_limit(format)
    with pytest.raises(ValueError, match="PDF／EPUB"):
        V.validate_ebook_file(NoFilesystem(), format, cancel=lambda: pytest.fail("format must be checked first"))


@pytest.mark.parametrize("size", [EPUB_CAP + 1, PDF_CAP])
def test_native_sparse_pdf_above_old_limit_through_exact_new_limit_passes(tmp_path, monkeypatch, request, size):
    path = tmp_path / "owned-large.pdf"
    native = _sparse_pdf(path, size)
    before = path.stat()
    reads, opened = _observe_reads(monkeypatch, path)
    assert V.validate_ebook_file(path, "pdf") == ".pdf"
    assert path.stat().st_size == before.st_size and path.stat().st_mtime_ns == before.st_mtime_ns
    assert len(opened) == 1 and len(reads) == 3
    assert sum(row["requested"] for row in reads) <= 1_114_128
    _record(request, "accepted-" + str(size), dict(native=native, reads=reads, accepted=True))


def test_native_sparse_pdf_one_byte_over_new_limit_is_refused_without_content_read(tmp_path, monkeypatch, request):
    path = tmp_path / "owned-over.pdf"
    native = _sparse_pdf(path, PDF_CAP + 1)
    reads, opened = _observe_reads(monkeypatch, path)
    with pytest.raises(ValueError, match="大小预算"):
        V.validate_ebook_file(path, "pdf")
    assert len(opened) == 1 and reads == []
    _record(request, "over-limit", dict(native=native, reads=reads, accepted=False))


def test_large_sparse_payload_cannot_use_pdf_ceiling_for_epub(tmp_path, monkeypatch, request):
    path = tmp_path / "owned-over-epub-cap.part"
    native = _sparse_pdf(path, EPUB_CAP + 1)
    reads, opened = _observe_reads(monkeypatch, path)
    monkeypatch.setattr(V, "_epub", lambda *_args: pytest.fail("over-cap EPUB reached ZIP parser"))
    with pytest.raises(ValueError, match="大小预算"):
        V.validate_ebook_file(path, "epub")
    assert len(opened) == 1 and reads == []
    _record(request, "epub-unchanged-cap", dict(native=native, reads=reads, accepted=False))


def test_pdf_maximum_prev_chain_retains_exact_read_budget(tmp_path, monkeypatch, request):
    path = tmp_path / "owned-chain.pdf"
    native = _sparse_pdf(path, PDF_CAP, previous_sections=15)
    reads, _opened = _observe_reads(monkeypatch, path)
    assert V.validate_ebook_file(path, "pdf") == ".pdf"
    assert len(reads) == 18 and sum(row["requested"] for row in reads) == 1_114_128
    _record(request, "max-prev-chain", dict(native=native, reads=reads, accepted=True))


def test_pdf_cancellation_stops_before_next_xref_read(tmp_path, monkeypatch, request):
    path = tmp_path / "owned-cancel.pdf"
    native = _sparse_pdf(path, PDF_CAP)
    reads, _opened = _observe_reads(monkeypatch, path)
    calls = []

    def cancelled():
        calls.append(True)
        return len(calls) == 3

    with pytest.raises(ValueError, match="取消"):
        V.validate_ebook_file(path, "pdf", cancel=cancelled)
    assert len(reads) == 2 and sum(row["requested"] for row in reads) == 65552
    _record(request, "cancelled-before-xref", dict(native=native, reads=reads, cancelled=True))


def test_already_cancelled_pdf_does_not_open_a_path(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "open", lambda *_args, **_kwargs: pytest.fail("cancelled before file access"))
    with pytest.raises(ValueError, match="取消"):
        V.validate_ebook_file(tmp_path / "never-created.pdf", "pdf", cancel=lambda: True)
