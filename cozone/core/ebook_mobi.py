"""Pure-Python bidirectional Kindle .mobi (MOBI 6) and .azw3 (KF8) reader and writer.

Implements PalmDB container framing, PalmDOC LZ77 compression/decompression with
UTF-8 codepoint-safe 4096-byte record chunking, MOBI 6 & KF8 (version 8) headers,
EXTH bibliographic & cover metadata, HTML assembly/sanitization, and atomic export
verified against ``cozone.core.ebook_validation``. Zero external binaries or pip
dependencies are required.
"""
from __future__ import annotations

import html
from html.parser import HTMLParser
import os
from pathlib import Path
import re
import struct
import tempfile
import time
import zlib

from . import durable
from .ebook_ast import (
    AnnotationItem,
    BookDocument,
    BookMetadata,
    ChapterNode,
    ExportOptions,
    MediaResource,
)
from .ebook_validation import MAX_FILE_BYTES, validate_ebook_file

PALMDOC_RECORD_SIZE = 4096
MOBI_MAGIC = b"BOOKMOBI"
PALMDOC_MAGIC = b"TEXtREAd"
EOF_RECORD = b"\xe9\x8e\x0d\x0a"

_MAX_EXPANDED_TEXT_BYTES = 128 * 1024 * 1024
_MAX_TOTAL_IMAGE_BYTES = 64 * 1024 * 1024
_MAX_PALMDB_RECORDS = 65535

_CONTROL_RECORD_PREFIXES = (
    b"FLIS",
    b"FCIS",
    b"FDST",
    b"BOUNDARY",
    b"INDX",
    b"SRCS",
    b"CMET",
    b"AUDI",
    b"VIDE",
    EOF_RECORD,
)

_B32_ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUV"

_HEAD_RE = re.compile(r"<head\b[^>]*>(.*?)</head\s*>", re.IGNORECASE | re.DOTALL)
_TITLE_RE = re.compile(r"<title\b[^>]*>(.*?)</title\s*>", re.IGNORECASE | re.DOTALL)
_STRIP_BLOCKS_RE = re.compile(
    r"<(script|style|head|guide|noscript|template|iframe|object|embed|form|svg)\b[^>]*>.*?</\1\s*>",
    re.IGNORECASE | re.DOTALL,
)
_PAGEBREAK_SPLIT_RE = re.compile(
    r"<mbp:pagebreak\b[^>]*/?>"
    r"|</mbp:pagebreak\s*>"
    r"|<div\b[^>]*\bclass\s*=\s*['\"]?mbp_pagebreak['\"]?[^>]*>\s*</div\s*>",
    re.IGNORECASE,
)
_SKIP_SECTION_RE = re.compile(
    r"""^\s*<div\b[^>]*\bdata-mobi-skip\s*=\s*["'](?:cover|toc)["']""",
    re.IGNORECASE,
)
_LEADING_ANCHORS_RE = re.compile(
    r"^(?:\s*<a\b[^>]*>\s*</a\s*>|\s*<a\b[^>]*/\s*>)+",
    re.IGNORECASE,
)
_LEADING_HEADING_RE = re.compile(
    r"^\s*<(h[1-3])\b[^>]*>(.*?)</\1\s*>",
    re.IGNORECASE | re.DOTALL,
)
_H1_START_RE = re.compile(r"<h1\b[^>]*>", re.IGNORECASE)
_H2_START_RE = re.compile(r"<h2\b[^>]*>", re.IGNORECASE)
_TAG_STRIP_RE = re.compile(r"<[^>]+>")
_WS_COLLAPSE_RE = re.compile(r"[ \t\f\v]+")

_CHAPTER_HEADING_LINE_RE = re.compile(
    r"^\s*(?:"
    r"(?:正文\s*)?第[零一二三四五六七八九十百千万〇两0-9]{1,9}[章节回卷集部篇](?:[\s：:、.\-—].{0,60}|$)"
    r"|(?:楔子|序章|序言|前言|引子|尾声|后记|番外(?:\s*.{0,30})?)"
    r"|(?:Chapter|CHAPTER|Part|Section)\s+[0-9IVXLCDM]+(?:[\s:.\-—].{0,60}|$)"
    r")\s*$"
)

_SKIP_SUBTREE_TAGS = frozenset({
    "script",
    "style",
    "head",
    "guide",
    "noscript",
    "template",
    "iframe",
    "object",
    "embed",
    "form",
    "svg",
})
_BLOCK_BREAK_TAGS = frozenset({
    "p",
    "div",
    "br",
    "hr",
    "li",
    "tr",
    "blockquote",
    "pre",
    "section",
    "article",
    "header",
    "footer",
    "aside",
    "nav",
    "dd",
    "dt",
    "figcaption",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
})


def _check_cancel(cancel) -> None:
    if cancel is not None and cancel():
        raise ValueError("MOBI/AZW3 操作已取消")


def _notify_progress(progress_cb, done: int, total: int, label: str = "") -> None:
    if progress_cb is None:
        return
    try:
        progress_cb(done, total, label)
    except TypeError:
        try:
            progress_cb(done, total)
        except TypeError:
            ratio = (done / total) if total > 0 else 1.0
            progress_cb(ratio)


def _to_kindle_b32(num: int, width: int = 4) -> str:
    if num <= 0:
        return "0" * width
    chars: list[str] = []
    val = num
    while val > 0:
        chars.append(_B32_ALPHABET[val & 31])
        val >>= 5
    return "".join(reversed(chars)).rjust(width, "0")


def _from_kindle_b32(token: str) -> int:
    val = 0
    for ch in token.strip().upper():
        idx = _B32_ALPHABET.find(ch)
        if idx < 0:
            return -1
        val = (val << 5) | idx
    return val


def _detect_image_mime(data: bytes) -> str:
    if len(data) >= 3 and data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if len(data) >= 8 and data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if len(data) >= 6 and data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if len(data) >= 2 and data[:2] == b"BM":
        return "image/bmp"
    return ""


def _mime_to_ext(mime: str) -> str:
    lowered = (mime or "").lower()
    if "png" in lowered:
        return ".png"
    if "gif" in lowered:
        return ".gif"
    if "webp" in lowered:
        return ".webp"
    if "bmp" in lowered:
        return ".bmp"
    return ".jpg"


def _is_control_record(data: bytes) -> bool:
    if not data:
        return True
    return any(data.startswith(prefix) for prefix in _CONTROL_RECORD_PREFIXES)


def split_utf8_records(data: bytes, max_block_bytes: int = PALMDOC_RECORD_SIZE) -> list[bytes]:
    """Split UTF-8 bytes into <= max_block_bytes blocks without splitting multi-byte codepoints."""
    if max_block_bytes < 4:
        raise ValueError("max_block_bytes 至少需要 4 字节以容纳完整 UTF-8 字符")
    if not data:
        return [b" "]
    blocks: list[bytes] = []
    pos = 0
    total = len(data)
    while pos < total:
        if total - pos <= max_block_bytes:
            blocks.append(data[pos:])
            break
        end = pos + max_block_bytes
        # UTF-8 continuation bytes have bit pattern 10xxxxxx ((byte & 0xC0) == 0x80).
        # Back up to the leading byte of the split codepoint so every block is valid UTF-8.
        while end > pos and (data[end] & 0xC0) == 0x80:
            end -= 1
        if end == pos:
            end = pos + max_block_bytes
        blocks.append(data[pos:end])
        pos = end
    return blocks


def palmdoc_compress(data: bytes) -> bytes:
    """Compress raw bytes using PalmDOC LZ77 encoding.

    Supports all four PalmDOC token types:
    - Literal single bytes (``0x00``, ``0x09..0x7f``)
    - Raw byte runs ``0x01..0x08`` (1..8 raw bytes, used for ``0x01..0x08`` & UTF-8 ``0x80..0xff``)
    - Distance-length LZ77 backreferences ``0x80..0xbf`` (distance 1..2047, length 3..10)
    - Space + ASCII character pairs ``0xc0..0xff`` (``' '`` + ``0x40..0x7f``)
    """
    if not data:
        return b""
    n = len(data)
    out = bytearray()
    raw_buf = bytearray()
    head_pos: dict[bytes, int] = {}
    prev_pos = [-1] * n

    def flush_raw() -> None:
        if raw_buf:
            out.append(len(raw_buf))
            out.extend(raw_buf)
            raw_buf.clear()

    def record_pos(idx: int) -> None:
        if idx + 3 <= n:
            tri = data[idx:idx + 3]
            prev = head_pos.get(tri, -1)
            prev_pos[idx] = prev
            head_pos[tri] = idx

    i = 0
    while i < n:
        # 1. Try 2-byte LZ77 distance-length backreference (length 3..10, distance 1..2047).
        best_len = 0
        best_dist = 0
        if i + 3 <= n:
            tri = data[i:i + 3]
            cand = head_pos.get(tri, -1)
            max_len = min(10, n - i)
            probes = 0
            while cand >= 0 and (i - cand) <= 2047 and probes < 12:
                probes += 1
                mlen = 3
                while mlen < max_len and data[cand + mlen] == data[i + mlen]:
                    mlen += 1
                if mlen > best_len:
                    best_len = mlen
                    best_dist = i - cand
                    if best_len == 10:
                        break
                cand = prev_pos[cand]

        if best_len >= 3:
            flush_raw()
            pair = 0x8000 | (best_dist << 3) | (best_len - 3)
            out.append((pair >> 8) & 0xFF)
            out.append(pair & 0xFF)
            for step in range(best_len):
                record_pos(i + step)
            i += best_len
            continue

        record_pos(i)
        b = data[i]

        # 2. Try 1-byte Space + ASCII (0x40..0x7F) pair -> 0xC0..0xFF.
        if b == 0x20 and i + 1 < n and 0x40 <= data[i + 1] <= 0x7F:
            flush_raw()
            out.append(data[i + 1] ^ 0x80)
            record_pos(i + 1)
            i += 2
            continue

        # 3. Direct literal (0x00 or 0x09..0x7F).
        # If raw_buf is already open (< 8 bytes), folding a single literal into it avoids
        # paying an extra length byte if another high/raw byte immediately follows.
        if b == 0x00 or 0x09 <= b <= 0x7F:
            if 0 < len(raw_buf) < 8:
                raw_buf.append(b)
                if len(raw_buf) == 8:
                    flush_raw()
            else:
                flush_raw()
                out.append(b)
            i += 1
            continue

        # 4. Bytes 0x01..0x08 and 0x80..0xFF must be emitted inside a 0x01..0x08 raw run.
        raw_buf.append(b)
        if len(raw_buf) == 8:
            flush_raw()
        i += 1

    flush_raw()
    return bytes(out)


def palmdoc_decompress(data: bytes) -> bytes:
    """Decompress a PalmDOC LZ77-compressed record into raw bytes."""
    if not data:
        return b""
    out = bytearray()
    n = len(data)
    i = 0
    while i < n:
        b = data[i]
        i += 1
        if b == 0x00 or 0x09 <= b <= 0x7F:
            out.append(b)
        elif 0x01 <= b <= 0x08:
            end = min(n, i + b)
            out.extend(data[i:end])
            i = end
        elif 0x80 <= b <= 0xBF:
            if i >= n:
                break
            b2 = data[i]
            i += 1
            pair = (b << 8) | b2
            distance = (pair >> 3) & 0x07FF
            length = (pair & 0x07) + 3
            cur_len = len(out)
            if 1 <= distance <= cur_len:
                if distance >= length:
                    start = cur_len - distance
                    out.extend(out[start:start + length])
                else:
                    for _ in range(length):
                        out.append(out[-distance])
        else:
            # 0xC0..0xFF -> ' ' + (b ^ 0x80)
            out.append(0x20)
            out.append(b ^ 0x80)
    return bytes(out)


def _trim_trailing_record_data(record: bytes, extra_flags: int) -> bytes:
    """Strip MOBI trailing extra data entries specified by Record 0 offset 0xF2 flags."""
    if not extra_flags or not record:
        return record
    flags = extra_flags >> 1
    while flags and record:
        if flags & 1:
            size = 0
            for byte_val in record[-4:]:
                if byte_val & 0x80:
                    size = 0
                size = (size << 7) | (byte_val & 0x7F)
            if 0 < size <= len(record):
                record = record[:-size]
        flags >>= 1
    if (extra_flags & 1) and record:
        multibyte_overlap = (record[-1] & 0x03) + 1
        if 0 < multibyte_overlap <= len(record):
            record = record[:-multibyte_overlap]
    return record


def _decode_mobi_bytes(raw: bytes, encoding_code: int) -> str:
    if not raw:
        return ""
    candidates: list[str] = []
    if encoding_code == 65001:
        candidates.extend(["utf-8", "gb18030", "cp1252"])
    elif encoding_code == 1252:
        candidates.extend(["cp1252", "utf-8", "latin-1"])
    else:
        candidates.extend(["utf-8", "gb18030", "cp1252", "latin-1"])
    for enc in candidates:
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _clean_inline_text(fragment_html: str) -> str:
    if not fragment_html:
        return ""
    stripped = _TAG_STRIP_RE.sub("", fragment_html)
    unescaped = html.unescape(stripped).replace("\xa0", " ")
    return _WS_COLLAPSE_RE.sub(" ", unescaped).strip()


class _SectionSanitizerParser(HTMLParser):
    """Sanitizes MOBI/KF8 HTML chapter fragments into XSS-free HTML and clean plain paragraphs."""

    def __init__(self, image_href_by_index: dict[int, str] | None = None) -> None:
        super().__init__(convert_charrefs=True)
        self._image_hrefs = image_href_by_index or {}
        self._skip_tags: list[str] = []
        self._skip_depths: list[int] = []
        self._in_pre = 0
        self._cur_kind = "p"
        self._cur_text: list[str] = []
        self._items: list[tuple[str, str]] = []

    def _flush_block(self) -> None:
        if not self._cur_text:
            self._cur_kind = "p"
            return
        raw = "".join(self._cur_text)
        self._cur_text.clear()
        if self._cur_kind == "code":
            cleaned = raw.strip("\r\n")
            if cleaned.strip():
                self._items.append(("code", cleaned))
        else:
            for line in raw.splitlines():
                norm = line.replace("\xa0", " ").strip()
                if norm:
                    self._items.append((self._cur_kind, norm))
        self._cur_kind = "p"

    def _resolve_img_href(self, attr_map: dict[str, str]) -> str:
        rec_raw = attr_map.get("recindex", "").strip()
        if rec_raw.isdigit():
            rec_num = int(rec_raw)
            if rec_num in self._image_hrefs:
                return self._image_hrefs[rec_num]
        src_raw = attr_map.get("src", "").strip()
        if src_raw.lower().startswith("kindle:embed:"):
            token = src_raw[13:].split("?", 1)[0].strip()
            rec_num = _from_kindle_b32(token)
            if rec_num in self._image_hrefs:
                return self._image_hrefs[rec_num]
        return ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        if self._skip_tags:
            if lower == self._skip_tags[-1]:
                self._skip_depths[-1] += 1
            return
        if lower in _SKIP_SUBTREE_TAGS:
            self._skip_tags.append(lower)
            self._skip_depths.append(1)
            return
        attr_map = {k.lower(): (v or "") for k, v in attrs if k}
        if attr_map.get("data-mobi-skip", "").strip().lower() in ("cover", "toc", "notes"):
            self._flush_block()
            self._skip_tags.append(lower)
            self._skip_depths.append(1)
            return
        if lower == "br":
            self._cur_text.append("\n")
            return
        if lower == "hr":
            self._flush_block()
            self._items.append(("hr", ""))
            return
        if lower == "img":
            href = self._resolve_img_href(attr_map)
            if href:
                self._flush_block()
                self._items.append(("img", href))
            return
        if lower in _BLOCK_BREAK_TAGS:
            self._flush_block()
            if lower in ("h1", "h2", "h3", "h4", "h5", "h6"):
                self._cur_kind = lower if lower in ("h1", "h2", "h3") else "h3"
            elif lower == "blockquote":
                self._cur_kind = "quote"
            elif lower == "pre":
                self._cur_kind = "code"
                self._in_pre += 1
            else:
                self._cur_kind = "p"

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        if self._skip_tags or lower in _SKIP_SUBTREE_TAGS:
            return
        if lower in ("br", "hr", "img"):
            self.handle_starttag(lower, attrs)

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if self._skip_tags:
            if lower == self._skip_tags[-1]:
                self._skip_depths[-1] -= 1
                if self._skip_depths[-1] <= 0:
                    self._skip_tags.pop()
                    self._skip_depths.pop()
            return
        if lower == "pre" and self._in_pre > 0:
            self._in_pre -= 1
        if lower in _BLOCK_BREAK_TAGS and lower != "br":
            self._flush_block()

    def handle_data(self, data: str) -> None:
        if not self._skip_tags and data:
            self._cur_text.append(data)

    def finalize(self) -> tuple[list[str], str]:
        self._flush_block()
        paragraphs: list[str] = []
        html_parts: list[str] = []
        for kind, val in self._items:
            if kind == "hr":
                html_parts.append("<hr/>")
                continue
            if kind == "img":
                esc_src = html.escape(val, quote=True)
                html_parts.append(f'<p><img src="{esc_src}" alt=""/></p>')
                continue
            esc_text = html.escape(val, quote=False)
            paragraphs.append(val)
            if kind in ("h1", "h2", "h3"):
                html_parts.append(f"<{kind}>{esc_text}</{kind}>")
            elif kind == "quote":
                html_parts.append(f"<blockquote><p>{esc_text}</p></blockquote>")
            elif kind == "code":
                html_parts.append(f"<pre><code>{esc_text}</code></pre>")
            else:
                html_parts.append(f"<p>{esc_text}</p>")
        return paragraphs, "\n".join(html_parts)


def _looks_like_standalone_toc(heading: str, raw_section: str, paragraphs: list[str]) -> bool:
    """Detect auto-generated inline TOC pages in third-party MOBI/AZW3 files."""
    norm_head = heading.strip().lower()
    first_para = paragraphs[0].strip().lower() if paragraphs else ""
    toc_titles = ("目录", "目 录", "contents", "table of contents")
    if norm_head not in toc_titles and first_para not in toc_titles:
        return False
    anchor_links = len(re.findall(r"<a\b[^>]*\bhref\s*=\s*['\"]#", raw_section, re.IGNORECASE))
    return anchor_links >= 2 and anchor_links >= max(2, len(paragraphs) // 2)


def _split_paragraphs_by_heading_lines(
    paragraphs: list[str],
    *,
    fallback_title: str,
) -> list[ChapterNode]:
    heading_indices = [
        idx for idx, line in enumerate(paragraphs)
        if len(line) <= 80 and _CHAPTER_HEADING_LINE_RE.match(line)
    ]
    if len(heading_indices) < 2:
        text = "\n\n".join(paragraphs)
        html_body = "\n".join(f"<p>{html.escape(p, quote=False)}</p>" for p in paragraphs)
        return [
            ChapterNode(
                index=0,
                title=fallback_title,
                content_text=text,
                content_html=html_body,
            )
        ]

    chapters: list[ChapterNode] = []
    if heading_indices[0] > 0:
        pre_paras = paragraphs[:heading_indices[0]]
        chapters.append(
            ChapterNode(
                index=0,
                title="序言",
                content_text="\n\n".join(pre_paras),
                content_html="\n".join(f"<p>{html.escape(p, quote=False)}</p>" for p in pre_paras),
            )
        )

    for pos, start_idx in enumerate(heading_indices):
        end_idx = heading_indices[pos + 1] if pos + 1 < len(heading_indices) else len(paragraphs)
        ch_title = paragraphs[start_idx].strip()
        body_paras = paragraphs[start_idx + 1:end_idx]
        chapters.append(
            ChapterNode(
                index=len(chapters),
                title=ch_title,
                content_text="\n\n".join(body_paras),
                content_html="\n".join(f"<p>{html.escape(p, quote=False)}</p>" for p in body_paras),
            )
        )
    return chapters


def _split_html_by_heading_tags(raw_html: str) -> list[str]:
    matches = list(_H1_START_RE.finditer(raw_html))
    if len(matches) < 2:
        h2_matches = list(_H2_START_RE.finditer(raw_html))
        if len(h2_matches) >= len(matches) and len(h2_matches) >= 1:
            matches = h2_matches
    if not matches:
        return [raw_html]
    sections: list[str] = []
    if matches[0].start() > 0:
        prefix = raw_html[:matches[0].start()].strip()
        if _clean_inline_text(prefix):
            sections.append(prefix)
    for idx, match in enumerate(matches):
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(raw_html)
        sections.append(raw_html[match.start():end])
    return sections


def _extract_chapters_from_html(
    full_html: str,
    *,
    book_title: str,
    image_href_by_index: dict[int, str],
    cancel=None,
) -> list[ChapterNode]:
    cleaned = _STRIP_BLOCKS_RE.sub("", full_html)
    cleaned = re.sub(r"</?(?:html|body)\b[^>]*>", "", cleaned, flags=re.IGNORECASE)

    raw_sections = _PAGEBREAK_SPLIT_RE.split(cleaned)
    kept_sections: list[str] = []
    for sec in raw_sections:
        _check_cancel(cancel)
        trimmed = sec.strip()
        if not trimmed:
            continue
        if _SKIP_SECTION_RE.match(trimmed):
            continue
        kept_sections.append(trimmed)

    if len(kept_sections) <= 1 and kept_sections:
        kept_sections = _split_html_by_heading_tags(kept_sections[0])

    parsed_candidates: list[tuple[str, str, list[str], str]] = []
    for sec in kept_sections:
        _check_cancel(cancel)
        body_part = _LEADING_ANCHORS_RE.sub("", sec).lstrip()
        heading_text = ""
        has_explicit_heading = False
        m_head = _LEADING_HEADING_RE.match(body_part)
        if m_head is not None:
            has_explicit_heading = True
            heading_text = _clean_inline_text(m_head.group(2))
            body_part = body_part[m_head.end():]

        parser = _SectionSanitizerParser(image_href_by_index)
        parser.feed(body_part)
        parser.close()
        paragraphs, clean_body_html = parser.finalize()

        if not has_explicit_heading and not paragraphs and not clean_body_html:
            continue
        parsed_candidates.append((heading_text, sec, paragraphs, clean_body_html))

    # Filter out standalone TOC sections only when real content chapters also exist.
    if len(parsed_candidates) >= 2:
        non_toc = [
            item for item in parsed_candidates
            if not _looks_like_standalone_toc(item[0], item[1], item[2])
        ]
        if non_toc:
            parsed_candidates = non_toc

    if not parsed_candidates:
        return [
            ChapterNode(
                index=0,
                title=book_title or "正文",
                content_text="",
                content_html="",
            )
        ]

        # If everything landed in a single unsplit section without HTML headings, try plain heading lines.
    if len(parsed_candidates) == 1 and not parsed_candidates[0][0]:
        only_paras = parsed_candidates[0][2]
        if len(only_paras) >= 2:
            line_split = _split_paragraphs_by_heading_lines(
                only_paras,
                fallback_title=book_title or "正文",
            )
            if len(line_split) >= 2:
                return line_split

    chapters: list[ChapterNode] = []
    for heading_text, _raw_sec, paragraphs, clean_body_html in parsed_candidates:
        ch_idx = len(chapters)
        title = heading_text
        body_paras = paragraphs
        if not title and body_paras and len(body_paras[0]) <= 80 and _CHAPTER_HEADING_LINE_RE.match(body_paras[0]):
            title = body_paras[0]
            body_paras = body_paras[1:]
            clean_body_html = "\n".join(f"<p>{html.escape(p, quote=False)}</p>" for p in body_paras)
        if not title:
            title = (book_title or "正文") if len(parsed_candidates) == 1 else f"第 {ch_idx + 1} 章"
        chapters.append(
            ChapterNode(
                index=ch_idx,
                title=title,
                content_text="\n\n".join(body_paras),
                content_html=clean_body_html,
                href=f"ch_{ch_idx:04d}.html",
            )
        )
    return chapters


def _parse_exth_block(rec0: bytes, exth_offset: int, encoding_code: int) -> dict[int, list[bytes]]:
    result: dict[int, list[bytes]] = {}
    if exth_offset + 12 > len(rec0) or rec0[exth_offset:exth_offset + 4] != b"EXTH":
        return result
    exth_len, exth_count = struct.unpack_from(">II", rec0, exth_offset + 4)
    limit = min(len(rec0), exth_offset + exth_len) if exth_len >= 12 else len(rec0)
    pos = exth_offset + 12
    for _ in range(min(exth_count, 4096)):
        if pos + 8 > limit:
            break
        rec_type, rec_len = struct.unpack_from(">II", rec0, pos)
        if rec_len < 8 or pos + rec_len > limit:
            break
        payload = rec0[pos + 8:pos + rec_len]
        result.setdefault(rec_type, []).append(payload)
        pos += rec_len
    del encoding_code
    return result


def _parse_record0_header(rec0: bytes) -> dict[str, object]:
    if len(rec0) < 16:
        raise ValueError("MOBI Record 0 头部长度不足 16 字节")
    (
        compression,
        _unused,
        text_length,
        text_rec_count,
        record_size,
        encryption_type,
        _unknown,
    ) = struct.unpack_from(">HHIHHHH", rec0, 0)
    if encryption_type != 0:
        raise ValueError("不支持受 DRM 加密保护的 MOBI/AZW3 文件")
    if compression == 17480:
        raise ValueError("暂不支持 HUFF/CDIC 旧版字典压缩的 MOBI 文件")
    if compression not in (1, 2):
        raise ValueError(f"不支持的 PalmDOC 压缩类型：{compression}")

    info: dict[str, object] = {
        "compression": compression,
        "text_length": text_length,
        "text_rec_count": text_rec_count,
        "record_size": record_size or PALMDOC_RECORD_SIZE,
        "encoding_code": 65001,
        "mobi_version": 2,
        "full_name": "",
        "locale": 0,
        "first_image_index": 0xFFFFFFFF,
        "extra_flags": 0,
        "exth": {},
    }

    if len(rec0) < 24 or rec0[16:20] != b"MOBI":
        return info

    mobi_header_len = struct.unpack_from(">I", rec0, 20)[0]
    if mobi_header_len < 20:
        raise ValueError("MOBI 头部长度字段无效")
    mobi_end = min(len(rec0), 16 + mobi_header_len)

    encoding_code = struct.unpack_from(">I", rec0, 28)[0] if mobi_end >= 32 else 65001
    mobi_version = struct.unpack_from(">I", rec0, 36)[0] if mobi_end >= 40 else 6
    full_name_off = struct.unpack_from(">I", rec0, 84)[0] if mobi_end >= 92 else 0
    full_name_len = struct.unpack_from(">I", rec0, 88)[0] if mobi_end >= 92 else 0
    locale = struct.unpack_from(">I", rec0, 92)[0] if mobi_end >= 96 else 0
    first_image_idx = struct.unpack_from(">I", rec0, 108)[0] if mobi_end >= 112 else 0xFFFFFFFF
    exth_flags = struct.unpack_from(">I", rec0, 128)[0] if mobi_end >= 132 else 0
    drm_offset = struct.unpack_from(">I", rec0, 168)[0] if mobi_end >= 172 else 0xFFFFFFFF
    drm_count = struct.unpack_from(">I", rec0, 172)[0] if mobi_end >= 176 else 0
    if drm_offset not in (0xFFFFFFFF, 0) and drm_offset < len(rec0) and drm_count > 0:
        raise ValueError("不支持受 DRM 加密保护的 MOBI/AZW3 文件")

    extra_flags = 0
    if mobi_end >= 244 and mobi_version < 0xFFFFFFFF:
        extra_flags = struct.unpack_from(">H", rec0, 242)[0]

    full_name = ""
    if 0 < full_name_len <= 4096 and full_name_off + full_name_len <= len(rec0):
        raw_name = rec0[full_name_off:full_name_off + full_name_len].rstrip(b"\x00")
        full_name = _decode_mobi_bytes(raw_name, encoding_code).strip()

    exth_map: dict[int, list[bytes]] = {}
    if exth_flags & 0x40:
        exth_map = _parse_exth_block(rec0, 16 + mobi_header_len, encoding_code)

    info.update({
        "encoding_code": encoding_code,
        "mobi_version": mobi_version,
        "full_name": full_name,
        "locale": locale,
        "first_image_index": first_image_idx,
        "extra_flags": extra_flags,
        "exth": exth_map,
    })
    return info


def parse_mobi_file(path: Path | str, *, cancel=None) -> BookDocument:
    """Parse a Kindle ``.mobi`` or ``.azw3`` (PalmDB / MOBI 6 / KF8) file into a ``BookDocument``."""
    _check_cancel(cancel)
    file_path = Path(os.fspath(path))
    ext_hint = "azw3" if file_path.suffix.lower() == ".azw3" else "mobi"
    validate_ebook_file(file_path, ext_hint, cancel=cancel)

    raw_file = file_path.read_bytes()
    size = len(raw_file)
    if size < 78 or size > MAX_FILE_BYTES:
        raise ValueError("电子书文件校验失败：MOBI/AZW3 文件大小越界")

    pdb_name_raw = raw_file[:32].split(b"\x00", 1)[0]
    pdb_magic = raw_file[60:68]
    if pdb_magic not in (MOBI_MAGIC, PALMDOC_MAGIC):
        raise ValueError("电子书文件校验失败：不是可识别的 MOBI/AZW3 文件")

    num_records = struct.unpack_from(">H", raw_file, 76)[0]
    table_end = 78 + num_records * 8
    if num_records < 2 or table_end > size:
        raise ValueError("电子书文件校验失败：PalmDB 记录目录无效")

    offsets: list[int] = []
    for idx in range(num_records):
        rec_offset = struct.unpack_from(">I", raw_file, 78 + idx * 8)[0]
        if rec_offset < table_end or rec_offset > size:
            raise ValueError("电子书文件校验失败：PalmDB 记录偏移越界")
        offsets.append(rec_offset)

    for idx in range(num_records - 1):
        if offsets[idx + 1] < offsets[idx]:
            raise ValueError("电子书文件校验失败：PalmDB 记录偏移顺序损坏")

    def get_record(rec_idx: int) -> bytes:
        start = offsets[rec_idx]
        end = offsets[rec_idx + 1] if rec_idx + 1 < num_records else size
        return raw_file[start:end]

    base_rec0_idx = 0
    hdr = _parse_record0_header(get_record(0))
    primary_first_image_idx = int(hdr["first_image_index"])  # type: ignore[arg-type]
    primary_exth: dict[int, list[bytes]] = hdr["exth"]  # type: ignore[assignment]

    # Handle combo files whose MOBI6 section is only a tiny KF8 notice stub while EXTH 121 points to KF8.
    if 121 in primary_exth and len(primary_exth[121][0]) >= 4:
        boundary_idx = struct.unpack_from(">I", primary_exth[121][0], 0)[0]
        if (
            0 < boundary_idx + 1 < num_records
            and get_record(boundary_idx).startswith(b"BOUNDARY")
            and int(hdr["text_length"]) < 2048  # type: ignore[arg-type]
        ):
            kf8_hdr = _parse_record0_header(get_record(boundary_idx + 1))
            if int(kf8_hdr["text_length"]) > int(hdr["text_length"]):  # type: ignore[arg-type]
                base_rec0_idx = boundary_idx + 1
                hdr = kf8_hdr

    compression = int(hdr["compression"])  # type: ignore[arg-type]
    text_rec_count = int(hdr["text_rec_count"])  # type: ignore[arg-type]
    encoding_code = int(hdr["encoding_code"])  # type: ignore[arg-type]
    mobi_version = int(hdr["mobi_version"])  # type: ignore[arg-type]
    extra_flags = int(hdr["extra_flags"])  # type: ignore[arg-type]
    exth_map: dict[int, list[bytes]] = hdr["exth"]  # type: ignore[assignment]

    if text_rec_count < 1 or base_rec0_idx + text_rec_count >= num_records:
        raise ValueError("电子书文件校验失败：MOBI 文本记录范围无效")

    decompressed_parts: list[bytes] = []
    expanded_total = 0
    for offset_idx in range(1, text_rec_count + 1):
        _check_cancel(cancel)
        rec_bytes = get_record(base_rec0_idx + offset_idx)
        if rec_bytes == EOF_RECORD:
            break
        rec_bytes = _trim_trailing_record_data(rec_bytes, extra_flags)
        chunk = rec_bytes if compression == 1 else palmdoc_decompress(rec_bytes)
        expanded_total += len(chunk)
        if expanded_total > _MAX_EXPANDED_TEXT_BYTES:
            raise ValueError("电子书文件校验失败：MOBI 解压文本超过安全内存预算")
        decompressed_parts.append(chunk)

    raw_text_bytes = b"".join(decompressed_parts)
    full_html = _decode_mobi_bytes(raw_text_bytes, encoding_code)

    def exth_str(code: int) -> str:
        entries = exth_map.get(code) or primary_exth.get(code)
        if not entries:
            return ""
        return _decode_mobi_bytes(entries[0], encoding_code).strip()

    # Extract authors (EXTH 100 supports multiple entries).
    author_entries = exth_map.get(100) or primary_exth.get(100) or []
    authors_list: list[str] = []
    for raw_author in author_entries:
        decoded_author = _decode_mobi_bytes(raw_author, encoding_code).strip()
        if not decoded_author:
            continue
        if len(author_entries) == 1 and ";" in decoded_author:
            authors_list.extend(p.strip() for p in decoded_author.split(";") if p.strip())
        else:
            authors_list.append(decoded_author)

    publisher = exth_str(101)
    description = exth_str(103)
    if description and "<" in description and ">" in description:
        description = _clean_inline_text(description)
    isbn = exth_str(104)
    category = exth_str(105)
    pub_year = exth_str(106)
    updated_title = exth_str(503)
    language = exth_str(524)
    if not language:
        locale_val = int(hdr["locale"])  # type: ignore[arg-type]
        language = "en" if (locale_val & 0xFF) == 0x09 else "zh"

    html_head_title = ""
    head_match = _HEAD_RE.search(full_html[:32768])
    if head_match is not None:
        title_match = _TITLE_RE.search(head_match.group(1))
        if title_match is not None:
            html_head_title = _clean_inline_text(title_match.group(1))

    pdb_fallback_title = _decode_mobi_bytes(pdb_name_raw, encoding_code).strip()
    book_title = (
        updated_title
        or str(hdr["full_name"]).strip()
        or html_head_title
        or pdb_fallback_title
        or file_path.stem
    )

    # Resolve image table and EXTH 201 cover record.
    first_img_idx = int(hdr["first_image_index"])  # type: ignore[arg-type]
    if not (0 < first_img_idx < num_records) and 0 < primary_first_image_idx < num_records:
        first_img_idx = primary_first_image_idx

    cover_bytes = b""
    cover_mime = "image/jpeg"
    cover_rec_idx = -1
    cover_entries = exth_map.get(201) or primary_exth.get(201)
    if cover_entries and len(cover_entries[0]) >= 4:
        cover_offset = struct.unpack_from(">I", cover_entries[0], 0)[0]
        if cover_offset != 0xFFFFFFFF:
            candidates: list[int] = []
            if 0 < first_img_idx < num_records and first_img_idx + cover_offset < num_records:
                candidates.append(first_img_idx + cover_offset)
            if 0 < cover_offset < num_records:
                candidates.append(cover_offset)
            for cand_idx in candidates:
                cand_data = get_record(cand_idx)
                if cand_data and not _is_control_record(cand_data) and len(cand_data) <= _MAX_TOTAL_IMAGE_BYTES:
                    cover_bytes = cand_data
                    cover_mime = _detect_image_mime(cand_data) or "image/jpeg"
                    cover_rec_idx = cand_idx
                    break

    # Collect embedded image resources (1-based recindex relative to first_img_idx).
    resources: dict[str, MediaResource] = {}
    image_href_by_index: dict[int, str] = {}
    if 0 < first_img_idx < num_records:
        img_budget = len(cover_bytes)
        max_scan = min(num_records, first_img_idx + 2048)
        for rec_idx in range(first_img_idx, max_scan):
            _check_cancel(cancel)
            img_data = get_record(rec_idx)
            if _is_control_record(img_data):
                break
            mime = _detect_image_mime(img_data)
            if not mime:
                continue
            rel_num = (rec_idx - first_img_idx) + 1
            if rec_idx == cover_rec_idx:
                continue
            if img_budget + len(img_data) > _MAX_TOTAL_IMAGE_BYTES:
                break
            img_budget += len(img_data)
            ext = _mime_to_ext(mime)
            media_id = f"img_{rel_num:04d}"
            href = f"images/{media_id}{ext}"
            resources[media_id] = MediaResource(
                media_id=media_id,
                href=href,
                mime_type=mime,
                data=img_data,
            )
            image_href_by_index[rel_num] = href

    chapters = _extract_chapters_from_html(
        full_html,
        book_title=book_title,
        image_href_by_index=image_href_by_index,
        cancel=cancel,
    )

    fmt_hint = "azw3" if (ext_hint == "azw3" or mobi_version >= 8) else "mobi"
    metadata = BookMetadata(
        title=book_title,
        authors=tuple(authors_list),
        isbn=isbn,
        language=language,
        publisher=publisher,
        pub_year=pub_year,
        category=category,
        description=description,
        cover_bytes=cover_bytes,
        cover_mime=cover_mime,
        format_hint=fmt_hint,
    )
    return BookDocument(metadata=metadata, chapters=chapters, resources=resources)


def _format_img_tag(rec_num_1based: int, mime: str, alt: str, *, is_kf8: bool) -> str:
    esc_alt = html.escape(alt, quote=True)
    rec_attr = f"{rec_num_1based:05d}"
    if is_kf8:
        b32 = _to_kindle_b32(rec_num_1based, 4)
        safe_mime = html.escape(mime or "image/jpeg", quote=True)
        return f'<img src="kindle:embed:{b32}?mime={safe_mime}" recindex="{rec_attr}" alt="{esc_alt}"/>'
    return f'<img recindex="{rec_attr}" alt="{esc_alt}"/>'


class _ExportHtmlResourceRewriter(HTMLParser):
    """Renders chapter HTML containing inline <img> references into clean Kindle HTML."""

    def __init__(
        self,
        p_open: str,
        resource_rec_map: dict[str, tuple[int, str]],
        *,
        is_kf8: bool,
    ) -> None:
        super().__init__(convert_charrefs=True)
        self._p_open = p_open
        self._res_map = resource_rec_map
        self._is_kf8 = is_kf8
        self._skip_depth = 0
        self._cur_text: list[str] = []
        self._out: list[str] = []

    def _flush_text(self) -> None:
        if not self._cur_text:
            return
        raw = "".join(self._cur_text)
        self._cur_text.clear()
        for line in raw.splitlines():
            clean = line.replace("\xa0", " ").strip()
            if clean:
                self._out.append(f"{self._p_open}{html.escape(clean, quote=False)}</p>")

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        if lower in _SKIP_SUBTREE_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        if lower == "br":
            self._cur_text.append("\n")
            return
        if lower == "hr":
            self._flush_text()
            self._out.append("<hr/>")
            return
        if lower == "img":
            attr_map = {k.lower(): (v or "").strip() for k, v in attrs if k}
            src = attr_map.get("src", "")
            alt = attr_map.get("alt", "")
            lookup = self._res_map.get(src) or self._res_map.get(src.lstrip("./"))
            if lookup is not None:
                self._flush_text()
                rec_num, r_mime = lookup
                img_html = _format_img_tag(rec_num, r_mime, alt, is_kf8=self._is_kf8)
                self._out.append(f'<p align="center" style="text-indent:0">{img_html}</p>')
            return
        if lower in _BLOCK_BREAK_TAGS:
            self._flush_text()

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        if self._skip_depth == 0 and lower in ("br", "hr", "img"):
            self.handle_starttag(lower, attrs)

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if lower in _SKIP_SUBTREE_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth == 0 and lower in _BLOCK_BREAK_TAGS and lower != "br":
            self._flush_text()

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0 and data:
            self._cur_text.append(data)

    def render(self) -> list[str]:
        self._flush_text()
        return self._out


def _assemble_kindle_html(
    doc: BookDocument,
    opts: ExportOptions,
    *,
    is_kf8: bool,
    has_cover_record: bool,
    cover_mime: str,
    resource_rec_map: dict[str, tuple[int, str]],
    annotations: list[AnnotationItem] | None = None,
    cancel=None,
) -> str:
    meta = doc.metadata
    book_title = (meta.title or "未命名书籍").strip()
    esc_book_title = html.escape(book_title, quote=False)

    indent_css = "2em" if opts.indent_paragraphs else "0"
    line_height = max(1.2, min(3.0, float(opts.line_spacing or 1.75)))

    parts: list[str] = [
        "<html>",
        "<head>",
        '<meta http-equiv="Content-Type" content="text/html; charset=utf-8"/>',
        f"<title>{esc_book_title}</title>",
        "<style>",
        f"body {{ line-height: {line_height:.2f}; }}",
        f"p {{ text-indent: {indent_css}; margin: 0.35em 0; }}",
        "h1, h2, h3 { text-indent: 0; margin: 1em 0 0.6em 0; }",
        ".toc-item { text-indent: 0; margin: 0.25em 0; }",
        "blockquote p { text-indent: 0; }",
        "</style>",
        "</head>",
        "<body>",
    ]

    chapters = list(doc.chapters)
    if not chapters:
        chapters = [
            ChapterNode(
                index=0,
                title=book_title,
                content_text=(meta.description or "").strip(),
            )
        ]

    if has_cover_record:
        img_tag = _format_img_tag(1, cover_mime, book_title, is_kf8=is_kf8)
        parts.append(
            f'<div class="cz-cover" data-mobi-skip="cover">'
            f'<p align="center" style="text-indent:0">{img_tag}</p>'
            f"</div>"
        )
        parts.append("<mbp:pagebreak/>")

    if opts.include_toc and chapters:
        parts.append('<div class="cz-toc" data-mobi-skip="toc">')
        parts.append('<p class="toc-title" style="text-indent:0"><b>目录</b></p>')
        for idx, ch in enumerate(chapters):
            ch_label = html.escape((ch.title or f"第 {idx + 1} 章").strip(), quote=False)
            parts.append(f'<p class="toc-item" style="text-indent:0"><a href="#ch_{idx}">{ch_label}</a></p>')
        parts.append("</div>")
        parts.append("<mbp:pagebreak/>")

    notes_by_chapter: dict[int, list[AnnotationItem]] = {}
    if opts.include_annotations and annotations:
        for note in annotations:
            notes_by_chapter.setdefault(note.chapter_index, []).append(note)

    p_open = '<p width="2em">' if opts.indent_paragraphs else '<p width="0">'
    for idx, ch in enumerate(chapters):
        _check_cancel(cancel)
        ch_title = (ch.title or f"第 {idx + 1} 章").strip()
        esc_ch_title = html.escape(ch_title, quote=False)
        parts.append(f'<a id="ch_{idx}" name="ch_{idx}"></a>')
        parts.append(f'<h2 id="sec_{idx}">{esc_ch_title}</h2>')

        if ch.blocks:
            for blk in ch.blocks:
                if blk.kind == "hr":
                    parts.append("<hr/>")
                elif blk.kind == "image" and blk.image_href in resource_rec_map:
                    rec_num, r_mime = resource_rec_map[blk.image_href]
                    img_html = _format_img_tag(rec_num, r_mime, blk.text or "", is_kf8=is_kf8)
                    parts.append(f'<p align="center" style="text-indent:0">{img_html}</p>')
                elif blk.kind in ("h1", "h2", "h3"):
                    raw_txt = (blk.text or "".join(sp.text for sp in blk.spans)).strip()
                    if raw_txt:
                        tag = "h3" if blk.kind in ("h1", "h2") else blk.kind
                        parts.append(f"<{tag}>{html.escape(raw_txt, quote=False)}</{tag}>")
                elif blk.kind == "quote":
                    raw_txt = (blk.text or "".join(sp.text for sp in blk.spans)).strip()
                    if raw_txt:
                        parts.append(f"<blockquote><p>{html.escape(raw_txt, quote=False)}</p></blockquote>")
                elif blk.kind == "code":
                    raw_txt = (blk.text or "".join(sp.text for sp in blk.spans)).strip("\r\n")
                    if raw_txt.strip():
                        parts.append(f"<pre><code>{html.escape(raw_txt, quote=False)}</code></pre>")
                else:
                    for para in [
                        line.strip()
                        for line in (blk.text or "".join(sp.text for sp in blk.spans)).splitlines()
                        if line.strip()
                    ]:
                        parts.append(f"{p_open}{html.escape(para, quote=False)}</p>")
        elif ch.content_html and "<img" in ch.content_html.lower() and resource_rec_map:
            rewriter = _ExportHtmlResourceRewriter(p_open, resource_rec_map, is_kf8=is_kf8)
            rewriter.feed(ch.content_html)
            rewriter.close()
            parts.extend(rewriter.render())
        else:
            for para in ch.plain_paragraphs():
                parts.append(f"{p_open}{html.escape(para, quote=False)}</p>")

        ch_notes = notes_by_chapter.get(ch.index) or notes_by_chapter.get(idx)
        if ch_notes:
            parts.append('<div class="cz-notes" data-mobi-skip="notes"><hr/>')
            for item in ch_notes:
                if item.quote_text.strip():
                    q_esc = html.escape(item.quote_text.strip(), quote=False)
                    parts.append(f'<p style="text-indent:0"><i>「{q_esc}」</i></p>')
                if item.note_text.strip():
                    n_esc = html.escape(item.note_text.strip(), quote=False)
                    parts.append(f'<p style="text-indent:0">批注：{n_esc}</p>')
            parts.append("</div>")

        if idx + 1 < len(chapters):
            parts.append("<mbp:pagebreak/>")

    parts.append("</body>")
    parts.append("</html>")
    return "\n".join(parts)


def _build_exth_bytes(
    meta: BookMetadata,
    *,
    has_cover_record: bool,
    image_count: int,
    is_kf8: bool,
) -> bytes:
    records: list[tuple[int, bytes]] = []
    for author in meta.authors:
        if author.strip():
            records.append((100, author.strip().encode("utf-8")))
    if meta.publisher.strip():
        records.append((101, meta.publisher.strip().encode("utf-8")))
    if meta.description.strip():
        records.append((103, meta.description.strip().encode("utf-8")))
    if meta.isbn.strip():
        records.append((104, meta.isbn.strip().encode("utf-8")))
    if meta.category.strip():
        records.append((105, meta.category.strip().encode("utf-8")))
    if meta.pub_year.strip():
        records.append((106, meta.pub_year.strip().encode("utf-8")))
    if has_cover_record:
        records.append((201, struct.pack(">I", 0)))
        records.append((203, struct.pack(">I", 0)))
    title_str = (meta.title or "未命名书籍").strip()
    records.append((503, title_str.encode("utf-8")))
    lang_str = (meta.language or "zh").strip()
    records.append((524, lang_str.encode("utf-8")))
    if is_kf8:
        records.append((125, struct.pack(">I", image_count)))
        records.append((131, struct.pack(">I", 0)))

    body = bytearray()
    for rec_type, payload in records:
        body.extend(struct.pack(">II", rec_type, 8 + len(payload)))
        body.extend(payload)

    exth_len = 12 + len(body)
    header = struct.pack(">4sII", b"EXTH", exth_len, len(records))
    pad_len = (4 - (exth_len % 4)) % 4
    return header + bytes(body) + (b"\x00" * pad_len)


def _build_flis_record() -> bytes:
    return b"FLIS" + struct.pack(">IHHIIHHIII", 8, 65, 0, 0, 0xFFFFFFFF, 1, 3, 3, 1, 0xFFFFFFFF)


def _build_fcis_record(text_length: int) -> bytes:
    return (
        b"FCIS"
        + struct.pack(">IIIIIIIII", 20, 16, 1, 0, text_length, 0, 32, 8, 0x00010001)
        + struct.pack(">I", 0)
    )


def _build_fdst_record(text_length: int) -> bytes:
    return b"FDST" + struct.pack(">IIII", 12, 1, 0, text_length)


def _build_record0(
    meta: BookMetadata,
    *,
    text_length: int,
    text_record_count: int,
    first_non_book_idx: int,
    first_image_idx: int,
    last_content_idx: int,
    flis_idx: int,
    fcis_idx: int,
    fdst_idx: int,
    has_cover_record: bool,
    image_count: int,
    mobi_version: int,
) -> bytes:
    is_kf8 = mobi_version >= 8
    palmdoc_hdr = struct.pack(
        ">HHIHHHH",
        2,  # compression: 2 = PalmDOC LZ77
        0,
        text_length,
        text_record_count,
        PALMDOC_RECORD_SIZE,
        0,  # encryption_type: 0 = unencrypted
        0,
    )

    mobi_header_len = 248
    exth_bytes = _build_exth_bytes(
        meta,
        has_cover_record=has_cover_record,
        image_count=image_count,
        is_kf8=is_kf8,
    )
    full_name_bytes = (meta.title or "未命名书籍").strip().encode("utf-8")
    full_name_offset = 16 + mobi_header_len + len(exth_bytes)
    full_name_length = len(full_name_bytes)

    lang_lower = (meta.language or "zh").strip().lower()
    locale = 0x0409 if lang_lower.startswith("en") else 0x0804
    uid = zlib.crc32(meta.stable_book_id().encode("utf-8")) & 0xFFFFFFFF or 1

    mobi_hdr = bytearray(mobi_header_len)
    mobi_hdr[0:4] = b"MOBI"
    struct.pack_into(">I", mobi_hdr, 4, mobi_header_len)
    struct.pack_into(">I", mobi_hdr, 8, 2)  # mobi_type: 2 = Mobipocket Book
    struct.pack_into(">I", mobi_hdr, 12, 65001)  # UTF-8
    struct.pack_into(">I", mobi_hdr, 16, uid)
    struct.pack_into(">I", mobi_hdr, 20, mobi_version)
    for idx_pos in range(24, 64, 4):
        struct.pack_into(">I", mobi_hdr, idx_pos, 0xFFFFFFFF)
    struct.pack_into(">I", mobi_hdr, 64, first_non_book_idx)
    struct.pack_into(">I", mobi_hdr, 68, full_name_offset)
    struct.pack_into(">I", mobi_hdr, 72, full_name_length)
    struct.pack_into(">I", mobi_hdr, 76, locale)
    struct.pack_into(">I", mobi_hdr, 80, 0)
    struct.pack_into(">I", mobi_hdr, 84, 0)
    struct.pack_into(">I", mobi_hdr, 88, mobi_version)
    struct.pack_into(">I", mobi_hdr, 92, first_image_idx)
    struct.pack_into(">IIII", mobi_hdr, 96, 0, 0, 0, 0)
    struct.pack_into(">I", mobi_hdr, 112, 0x40)  # EXTH flag bit 6 set
    struct.pack_into(">I", mobi_hdr, 148, 0xFFFFFFFF)
    struct.pack_into(">IIII", mobi_hdr, 152, 0xFFFFFFFF, 0, 0, 0)  # no DRM

    # Offsets below are relative to mobi_hdr (i.e. Record 0 offset - 16).
    if is_kf8:
        struct.pack_into(">II", mobi_hdr, 176, fdst_idx, 1)
    else:
        struct.pack_into(">HHI", mobi_hdr, 176, 1, min(0xFFFF, last_content_idx), 1)
    struct.pack_into(">II", mobi_hdr, 184, fcis_idx, 1)
    struct.pack_into(">II", mobi_hdr, 192, flis_idx, 1)
    struct.pack_into(">Q", mobi_hdr, 200, 0)
    struct.pack_into(">IIII", mobi_hdr, 208, 0xFFFFFFFF, 0, 0xFFFFFFFF, 0xFFFFFFFF)
    struct.pack_into(">HH", mobi_hdr, 224, 0, 0)  # extra_record_data_flags = 0 (offset 242 in Record 0)
    for idx_pos in range(228, mobi_header_len, 4):
        struct.pack_into(">I", mobi_hdr, idx_pos, 0xFFFFFFFF)

    rec0 = bytearray()
    rec0.extend(palmdoc_hdr)
    rec0.extend(mobi_hdr)
    rec0.extend(exth_bytes)
    rec0.extend(full_name_bytes)
    pad = 2 + ((4 - ((len(rec0) + 2) % 4)) % 4)
    rec0.extend(b"\x00" * pad)
    return bytes(rec0)


def _sanitize_pdb_name(title: str) -> bytes:
    ascii_chars = [ch if (" " <= ch <= "~" and ch not in '/\\:*?"<>|') else "_" for ch in (title or "")]
    slug = "".join(ascii_chars).strip(" _")
    if not slug or set(slug) == {"_"}:
        slug = "COZONE_EBOOK"
    encoded = slug.encode("ascii", errors="ignore")[:31]
    return encoded.ljust(32, b"\x00")


def _build_palmdb_container(title: str, records: list[bytes]) -> bytes:
    num_records = len(records)
    if num_records > _MAX_PALMDB_RECORDS:
        raise ValueError("电子书内容过大，超出单个 PalmDB 容器 65535 条记录上限")

    now_ts = int(time.time()) & 0xFFFFFFFF
    pdb_header = struct.pack(
        ">32sHHIIIIII4s4sIIH",
        _sanitize_pdb_name(title),
        0,
        0,
        now_ts,
        now_ts,
        0,
        0,
        0,
        0,
        b"BOOK",
        b"MOBI",
        max(1, 2 * num_records - 1),
        0,
        num_records,
    )

    rec_list = bytearray()
    offset = 78 + 8 * num_records + 2
    for idx, rec in enumerate(records):
        uid = (2 * idx) & 0xFFFFFF
        rec_list.extend(
            struct.pack(
                ">IBBBB",
                offset,
                0,
                (uid >> 16) & 0xFF,
                (uid >> 8) & 0xFF,
                uid & 0xFF,
            )
        )
        offset += len(rec)

    out = bytearray()
    out.extend(pdb_header)
    out.extend(rec_list)
    out.extend(b"\x00\x00")
    for rec in records:
        out.extend(rec)
    return bytes(out)


def _export_kindle_container(
    doc: BookDocument,
    out_path: Path | str,
    *,
    mobi_version: int,
    fmt_name: str,
    options: ExportOptions | None = None,
    annotations: list[AnnotationItem] | None = None,
    progress_cb=None,
    cancel=None,
) -> Path:
    _check_cancel(cancel)
    opts = options if options is not None else ExportOptions(fmt=fmt_name)
    is_kf8 = mobi_version >= 8
    target = Path(os.fspath(out_path))
    target.parent.mkdir(parents=True, exist_ok=True)

    meta = doc.metadata
    has_cover = bool(opts.include_cover and meta.cover_bytes)
    cover_mime = _detect_image_mime(meta.cover_bytes) or meta.cover_mime or "image/jpeg"

    image_records: list[bytes] = []
    if has_cover:
        image_records.append(meta.cover_bytes)

    resource_rec_map: dict[str, tuple[int, str]] = {}
    for res in doc.resources.values():
        if not res.data:
            continue
        r_mime = _detect_image_mime(res.data) or res.mime_type or "image/jpeg"
        image_records.append(res.data)
        rec_1based = len(image_records)
        if res.href:
            resource_rec_map[res.href] = (rec_1based, r_mime)
        if res.media_id:
            resource_rec_map[res.media_id] = (rec_1based, r_mime)

    html_str = _assemble_kindle_html(
        doc,
        opts,
        is_kf8=is_kf8,
        has_cover_record=has_cover,
        cover_mime=cover_mime,
        resource_rec_map=resource_rec_map,
        annotations=annotations,
        cancel=cancel,
    )
    utf8_bytes = html_str.encode("utf-8")
    raw_blocks = split_utf8_records(utf8_bytes, PALMDOC_RECORD_SIZE)
    text_length = sum(len(blk) for blk in raw_blocks)
    text_rec_count = len(raw_blocks)

    total_steps = text_rec_count + 2
    _notify_progress(progress_cb, 0, total_steps, meta.title)

    compressed_blocks: list[bytes] = []
    for idx, blk in enumerate(raw_blocks):
        _check_cancel(cancel)
        compressed_blocks.append(palmdoc_compress(blk))
        if (idx & 7) == 0 or idx + 1 == text_rec_count:
            _notify_progress(progress_cb, idx + 1, total_steps, meta.title)

    first_non_book_idx = text_rec_count + 1
    first_image_idx = (text_rec_count + 1) if image_records else 0xFFFFFFFF
    last_content_idx = text_rec_count + len(image_records)

    tail_records: list[bytes] = list(image_records)
    fdst_idx = 0xFFFFFFFF
    if is_kf8:
        fdst_idx = text_rec_count + 1 + len(tail_records)
        tail_records.append(_build_fdst_record(text_length))

    flis_idx = text_rec_count + 1 + len(tail_records)
    tail_records.append(_build_flis_record())
    fcis_idx = text_rec_count + 1 + len(tail_records)
    tail_records.append(_build_fcis_record(text_length))
    tail_records.append(EOF_RECORD)

    rec0 = _build_record0(
        meta,
        text_length=text_length,
        text_record_count=text_rec_count,
        first_non_book_idx=first_non_book_idx,
        first_image_idx=first_image_idx,
        last_content_idx=last_content_idx,
        flis_idx=flis_idx,
        fcis_idx=fcis_idx,
        fdst_idx=fdst_idx,
        has_cover_record=has_cover,
        image_count=len(image_records),
        mobi_version=mobi_version,
    )

    all_records = [rec0, *compressed_blocks, *tail_records]
    payload = _build_palmdb_container(meta.title, all_records)
    _notify_progress(progress_cb, text_rec_count + 1, total_steps, meta.title)

    fd: int | None = None
    fd_owned = False
    tmp_path: Path | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(
            prefix=".tmp_ebook_",
            suffix=f".{fmt_name}",
            dir=str(target.parent),
        )
        fd_owned = True
        tmp_path = Path(tmp_name)
        handle = os.fdopen(fd, "wb")
        fd_owned = False
        with handle:
            handle.write(payload)
            handle.flush()
            durable._sync(handle.fileno())
        _check_cancel(cancel)
        validate_ebook_file(tmp_path, fmt_name, cancel=cancel)
        roundtrip = parse_mobi_file(tmp_path, cancel=cancel)
        if not roundtrip.chapters:
            raise ValueError("MOBI/AZW3 导出自检失败：回读章节为空")
        durable._replace(tmp_path, target, durable.BACKGROUND_RETRIES, durable.BACKGROUND_MAX_WAIT)
    except BaseException:
        if fd_owned and fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
            fd_owned = False
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise

    _notify_progress(progress_cb, total_steps, total_steps, meta.title)
    return target


def export_mobi(
    doc: BookDocument,
    out_path: Path | str,
    *,
    options: ExportOptions | None = None,
    annotations: list[AnnotationItem] | None = None,
    progress_cb=None,
    cancel=None,
) -> Path:
    """Export a ``BookDocument`` to a Kindle MOBI 6 (``.mobi``) file."""
    return _export_kindle_container(
        doc,
        out_path,
        mobi_version=6,
        fmt_name="mobi",
        options=options,
        annotations=annotations,
        progress_cb=progress_cb,
        cancel=cancel,
    )


def export_azw3(
    doc: BookDocument,
    out_path: Path | str,
    *,
    options: ExportOptions | None = None,
    annotations: list[AnnotationItem] | None = None,
    progress_cb=None,
    cancel=None,
) -> Path:
    """Export a ``BookDocument`` to a Kindle KF8 (``.azw3``) file."""
    return _export_kindle_container(
        doc,
        out_path,
        mobi_version=8,
        fmt_name="azw3",
        options=options,
        annotations=annotations,
        progress_cb=progress_cb,
        cancel=cancel,
    )


__all__ = [
    "EOF_RECORD",
    "MOBI_MAGIC",
    "PALMDOC_MAGIC",
    "PALMDOC_RECORD_SIZE",
    "export_azw3",
    "export_mobi",
    "palmdoc_compress",
    "palmdoc_decompress",
    "parse_mobi_file",
    "split_utf8_records",
]
