"""Comic section: plain data, limits and the source protocol (v0.93).  No Qt, no network, no disk."""
from __future__ import annotations

from dataclasses import dataclass, field
import re
import struct
from typing import Callable, Protocol

MAX_IMAGE_BYTES = 64 << 20
MAX_PAGES = 5000
#: 60 million pixels are 240 MB decoded, just below the allocation limit of QImageReader (256 MB).
MAX_PIXELS = 60_000_000
Cancel = Callable[[], bool]


class ComicError(RuntimeError):
    """``kind``: network | limited | missing | unsupported | too_large | unsafe | external | cancelled."""

    def __init__(self, text: str, kind: str = "network"):
        super().__init__(text)
        self.kind = kind


@dataclass(frozen=True)
class ComicItem:
    source: str
    id: str
    title: str
    cover: str = ""
    subtitle: str = ""


@dataclass(frozen=True)
class ComicDetail:
    item: ComicItem
    description: str = ""
    authors: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()
    url: str = ""


@dataclass(frozen=True)
class Chapter:
    id: str
    title: str
    number: str = ""
    language: str = ""
    group: str = ""
    pages: int = 0
    external_url: str = ""


@dataclass(frozen=True)
class ComicPage:
    items: list[ComicItem] = field(default_factory=list)
    page: int = 1
    has_next: bool = False
    total: int = 0


@dataclass(frozen=True)
class ChapterPage:
    chapters: list[Chapter] = field(default_factory=list)
    page: int = 1
    has_next: bool = False
    total: int = 0


@dataclass(frozen=True)
class PageRef:
    chapter_id: str
    index: int
    name: str


class ComicSource(Protocol):
    key: str
    title: str
    online: bool

    def search(self, query: str, page: int, cancel: Cancel) -> ComicPage: ...
    def detail(self, comic_id: str, cancel: Cancel) -> ComicDetail: ...
    def chapters(self, comic_id: str, page: int, cancel: Cancel) -> ChapterPage: ...
    def pages(self, chapter_id: str, cancel: Cancel) -> list[PageRef]: ...
    def read(self, page: PageRef, cancel: Cancel) -> bytes: ...


def natural_key(text: str) -> tuple:
    """'p2' before 'p10'; the kind marker keeps numbers and words comparable."""
    return tuple((0, int(p), p) if p.isdecimal() and p.isascii() else (1, 0, p.casefold())
                 for p in re.split(r"([0-9]+)", text) if p)


def image_kind(data: bytes) -> str:
    """The format by content; '' = not an image this reader takes."""
    if data[:3] == b"\xff\xd8\xff":
        return "jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return ""


def image_size(data: bytes) -> tuple[int, int]:
    """(width, height) from the header alone; (0, 0) = not found.  Nothing is decoded."""
    kind = image_kind(data)
    try:
        if kind == "png":
            return struct.unpack(">II", data[16:24])
        if kind == "gif":
            return struct.unpack("<HH", data[6:10])
        if kind == "webp":
            chunk = data[12:16]
            if chunk == b"VP8X":
                return (1 + int.from_bytes(data[24:27], "little"), 1 + int.from_bytes(data[27:30], "little"))
            if chunk == b"VP8 ":
                w, h = struct.unpack("<HH", data[26:30])
                return w & 0x3FFF, h & 0x3FFF
            if chunk == b"VP8L":
                bits = int.from_bytes(data[21:25], "little")
                return 1 + (bits & 0x3FFF), 1 + ((bits >> 14) & 0x3FFF)
        if kind == "jpeg":
            at = 2
            while at + 9 < len(data):
                if data[at] != 0xFF:
                    at += 1
                    continue
                marker = data[at + 1]
                if marker == 0xFF:
                    at += 1
                elif marker in (0x01, *range(0xD0, 0xDA)):
                    at += 2
                elif 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                    h, w = struct.unpack(">HH", data[at + 5:at + 9])
                    return w, h
                else:
                    at += 2 + struct.unpack(">H", data[at + 2:at + 4])[0]
    except struct.error:
        pass
    return 0, 0


def sideways(data: bytes) -> bool:
    """A JPEG whose EXIF orientation turns it by 90 degrees (its header names width and height before the turn)."""
    if image_kind(data) != "jpeg":
        return False
    at = data.find(b"Exif\0\0", 0, 65536)
    tiff = data[at + 6:at + 6 + 4096] if at >= 0 else b""
    order = {b"II": "<", b"MM": ">"}.get(tiff[:2])
    if not order:
        return False
    try:
        start = struct.unpack_from(order + "I", tiff, 4)[0]
        for i in range(min(64, struct.unpack_from(order + "H", tiff, start)[0])):
            tag, _kind, _n, value = struct.unpack_from(order + "HHIH", tiff, start + 2 + 12 * i)
            if tag == 0x0112:
                return 5 <= value <= 8
    except struct.error:
        pass
    return False


def check_image(data: bytes) -> tuple[int, int]:
    """The size of an acceptable page; raises ComicError before anything is decoded."""
    if not image_kind(data):
        raise ComicError("这页的格式不支持", "unsupported")
    w, h = image_size(data)
    if w <= 0 or h <= 0:
        raise ComicError("这页已损坏", "unsupported")
    if w * h > MAX_PIXELS:
        raise ComicError("这页太大，无法显示", "too_large")
    return w, h


def stop_if(cancel: Cancel | None) -> None:
    if cancel is not None and cancel():
        raise ComicError("已取消", "cancelled")
