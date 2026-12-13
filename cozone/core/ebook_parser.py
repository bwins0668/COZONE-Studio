"""Bounded, zero-XSS, zero-external-dependency ebook parser producing BookDocument ASTs.

Supported formats:
- .epub (in-memory OCF/OPF/NCX/Nav reader, zero disk extraction, 64 MB image resource cap)
- .txt (encoding auto-detection + Chinese/English chapter regex + 6,000-char paragraph chunking)
- .fb2 (safe XML PullParser + base64 binary cover/images + recursive section extraction)
- .md / .markdown (YAML frontmatter + # / ## chapter split + GFM-to-sanitized-HTML)
- .html / .htm (encoding detection + <title> metadata + <h1>/<h2> chapter split + XSS sanitizer)
- .mobi / .azw3 (structural PalmDB validation + lazy delegation to cozone.core.ebook_mobi)
- .pdf (PySide6.QtPdf.QPdfDocument + QPdfBookmarkModel with pure-Python PDF stream fallback)
"""
from __future__ import annotations

import base64
from collections.abc import Callable
from dataclasses import dataclass
import html
from html.parser import HTMLParser
import mimetypes
import os
from pathlib import Path
import posixpath
import re
import stat
import struct
from typing import NoReturn
import unicodedata
from urllib.parse import unquote, urlsplit
import xml.etree.ElementTree as ET
from xml.parsers import expat
import zipfile
import zlib

from .ebook_ast import (
    BlockNode,
    BookDocument,
    BookMetadata,
    ChapterNode,
    MediaResource,
    normalize_category_key,
)
from . import ebook_validation as _ev

MAX_FILE_BYTES = _ev.MAX_FILE_BYTES
MAX_PDF_FILE_BYTES = _ev.MAX_PDF_FILE_BYTES
MAX_TXT_FILE_BYTES = _ev.MAX_TXT_FILE_BYTES
MAX_ENTRIES = _ev.MAX_ENTRIES
MAX_EXPANDED_BYTES = _ev.MAX_EXPANDED_BYTES
MAX_MEMBER_BYTES = 128 * 1024 * 1024
MAX_COMPRESSION_RATIO = 500
MAX_IMAGE_RESOURCE_BUDGET = 64 * 1024 * 1024
MAX_COVER_BYTES = 16 * 1024 * 1024
MAX_OPF_XML_BYTES = 4 * 1024 * 1024
MAX_FB2_XML_BYTES = MAX_TXT_FILE_BYTES
MAX_XML_DEPTH = 64
MAX_XML_NODES = 50000
MAX_FB2_XML_NODES = 600000
_READ_CHUNK = 65536

TXT_LONG_CHAPTER_THRESHOLD = 15000
TXT_VIRTUAL_CHUNK_TARGET = 6000

SUPPORTED_PARSE_EXTENSIONS: frozenset[str] = frozenset({
    ".epub",
    ".pdf",
    ".txt",
    ".mobi",
    ".azw3",
    ".fb2",
    ".md",
    ".markdown",
    ".html",
    ".htm",
})

_OCF_NS = "{urn:oasis:names:tc:opendocument:xmlns:container}"
_OPF_NS = "{http://www.idpf.org/2007/opf}"
_DC_NS = "{http://purl.org/dc/elements/1.1/}"
_ENC_NS = "{http://www.w3.org/2001/04/xmlenc#}"
_XLINK_HREF_KEYS = (
    "{http://www.w3.org/1999/xlink}href",
    "{http://www.gribuser.ru/xml/fictionbook/2.0/xlink}href",
    "l:href",
    "xlink:href",
    "href",
)
_FONT_OBFUSCATION_ALGOS = frozenset({
    "http://www.idpf.org/2008/embedding",
    "http://ns.adobe.com/pdf/enc#RC",
})

# HTML sanitizer whitelists and drop sets
_DROP_CONTENT_TAGS: frozenset[str] = frozenset({
    "script",
    "style",
    "iframe",
    "object",
    "embed",
    "form",
    "applet",
    "frame",
    "frameset",
    "noscript",
    "template",
    "head",
    "title",
    "meta",
    "link",
    "base",
    "audio",
    "video",
    "canvas",
    "button",
    "select",
    "textarea",
    "option",
})

_VOID_HTML_TAGS: frozenset[str] = frozenset({
    "area",
    "base",
    "br",
    "col",
    "embed",
    "hr",
    "img",
    "input",
    "link",
    "meta",
    "param",
    "source",
    "track",
    "wbr",
})

_ALLOWED_BLOCK_TAGS: frozenset[str] = frozenset({
    "p",
    "div",
    "section",
    "article",
    "blockquote",
    "pre",
    "ul",
    "ol",
    "li",
    "dl",
    "dt",
    "dd",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "table",
    "thead",
    "tbody",
    "tfoot",
    "tr",
    "th",
    "td",
    "caption",
    "figure",
    "figcaption",
})

_ALLOWED_INLINE_TAGS: frozenset[str] = frozenset({
    "span",
    "a",
    "strong",
    "b",
    "em",
    "i",
    "u",
    "s",
    "del",
    "ins",
    "code",
    "kbd",
    "samp",
    "sub",
    "sup",
    "small",
    "mark",
    "q",
    "cite",
    "abbr",
    "ruby",
    "rt",
    "rp",
})

_ALLOWED_VOID_TAGS: frozenset[str] = frozenset({"br", "hr", "img"})
_ALLOWED_TAGS: frozenset[str] = _ALLOWED_BLOCK_TAGS | _ALLOWED_INLINE_TAGS | _ALLOWED_VOID_TAGS

_PLAIN_BREAK_TAGS: frozenset[str] = frozenset({
    "p",
    "div",
    "section",
    "article",
    "blockquote",
    "pre",
    "li",
    "dt",
    "dd",
    "tr",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "figcaption",
    "caption",
    "table",
    "ul",
    "ol",
})

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_CTRL_WS_RE = re.compile(r"[\x00-\x20\x7f]+")
_HORIZ_WS_RE = re.compile(r"[ \t\f\v]+")
_XML_DECL_ENC_RE = re.compile(br'<\?xml[^>]{0,160}encoding=["\']([A-Za-z0-9._-]+)["\']', re.IGNORECASE)
_HTML_META_CHARSET_RE = re.compile(
    br'<meta[^>]{0,240}charset\s*=\s*["\']?\s*([A-Za-z0-9._-]+)',
    re.IGNORECASE,
)

# Strict XXE / DTD patterns
_XXE_STRICT_RE = re.compile(br"<!\s*(?:DOCTYPE|ENTITY|ELEMENT|ATTLIST|NOTATION)\b", re.IGNORECASE)
_XXE_ENTITY_RE = re.compile(br"<!\s*ENTITY\b", re.IGNORECASE)
_DOCTYPE_START_RE = re.compile(br"<!\s*DOCTYPE\b", re.IGNORECASE)
_DOCTYPE_ANY_RE = re.compile(br"<!\s*DOCTYPE\b[^>]*>", re.IGNORECASE | re.DOTALL)
_SAFE_XHTML_DOCTYPE_RE = re.compile(
    br"^<!\s*DOCTYPE\s+html(?:\s+PUBLIC\s+"
    br'"-//W3C//DTD\s+XHTML[^"]*"\s+'
    br'"https?://www\.w3\.org/TR/[^"]*")?\s*>$',
    re.IGNORECASE,
)

# Chinese & English wild TXT / classical / web-novel chapter heading regexes
_CN_NUM_CHARS = "零一二三四五六七八九十百千万〇两壹贰叁肆伍陆柒捌玖拾佰仟0-9"

_TXT_CN_VOLUME_PURE_RE = re.compile(
    rf"^(?:【\s*)?(?:"
    rf"(?:(?:正文|VIP|vip)\s*卷)(?:$|[\s：:·—\-、】].{{0,48}}$)"
    rf"|(?:正文\s*)?第\s*[{_CN_NUM_CHARS}]{{1,9}}\s*[卷部册](?:\s*】)?(?:$|[\s：:·—\-、].{{0,48}}$)"
    rf"|卷(?:之)?\s*[{_CN_NUM_CHARS}上中下前后外终]{{1,9}}(?:\s*】)?(?:$|[\s：:·—\-、].{{0,48}}$)"
    rf"|(?:上|中|下|前|后|外|终)卷(?:\s*】)?(?:$|[\s：:·—\-、].{{0,48}}$)"
    rf")$"
)

_TXT_EN_VOLUME_PURE_RE = re.compile(
    r"^(?:【\s*)?(?:Volume|VOLUME|Vol\.?|VOL\.?|Book|BOOK)\s+[0-9IVXLCDMivxlcdm]+"
    r"(?:\s*】)?(?:$|[\s:：·—\-.)].{0,48}$)"
)

_TXT_CN_COMPOUND_VOL_CH_RE = re.compile(
    rf"^(?:(?:正文(?:卷)?|VIP卷|vip卷)\s*)?"
    rf"(?:第\s*[{_CN_NUM_CHARS}]{{1,9}}\s*[卷部册]|卷(?:之)?\s*[{_CN_NUM_CHARS}上中下前后外终]{{1,9}})"
    rf"(?:[\s：:·—\-、]+[^\s第]{{1,24}})?[\s：:·—\-、]+"
    rf"第\s*[{_CN_NUM_CHARS}]{{1,9}}\s*[章节回集幕篇折话].{{0,48}}$"
)

_TXT_CN_SECTION_RE = re.compile(
    rf"^(?:【\s*)?(?:正文\s*)?第\s*[{_CN_NUM_CHARS}]{{1,9}}\s*节"
    rf"(?:\s*】)?(?:$|[\s：:·—\-、【（(].{{0,48}}$|[^\s。！？；，,]{{1,24}}$)"
)

_TXT_CN_CHAPTER_RE = re.compile(
    rf"^(?:【\s*)?(?:(?:正文(?:卷)?|VIP卷|vip卷)\s*)?"
    rf"第\s*[{_CN_NUM_CHARS}]{{1,9}}\s*[章回集部幕篇折话卷]"
    rf"(?:\s*】)?(?:$|[\s：:·—\-、【（(].{{0,48}}$|[^\s。！？；，,]{{1,24}}$)"
)

_TXT_CN_SPECIAL_RE = re.compile(
    rf"^(?:【\s*)?(?:"
    rf"(?:楔子|序章|序言|序幕|序曲|序|前言|引子|尾声|终章|终幕|大结局|后记|跋|完本感言)"
    rf"(?:\s*】)?(?:$|[\s：:·—\-、].{{0,36}}$)"
    rf"|(?:番外|外传|前传)(?:篇|卷|章)?(?:\s*[{_CN_NUM_CHARS}]{{0,6}})"
    rf"(?:\s*】)?(?:$|[\s：:·—\-、].{{0,36}}$)"
    rf")$"
)

_TXT_EN_SECTION_RE = re.compile(
    r"^(?:Section|SECTION)\s+[0-9IVXLCDMivxlcdm]+(?:$|[\s:：·—\-.)].{0,48}$)"
)

_TXT_EN_CHAPTER_RE = re.compile(
    r"^(?:"
    r"(?:Chapter|CHAPTER|Part|PART|Act|ACT|Episode|EPISODE)\s+[0-9IVXLCDMivxlcdm]+"
    r"(?:$|[\s:：·—\-.)].{0,48}$)"
    r"|(?:Prologue|PROLOGUE|Epilogue|EPILOGUE|Interlude|INTERLUDE|Preface|PREFACE|Afterword|AFTERWORD)"
    r"(?:$|[\s:：·—\-].{0,44}$)"
    r")$"
)

_TXT_BRACKET_NUM_RE = re.compile(
    r"^(?:【\s*0*\d{1,5}\s*】|\[\s*0*\d{1,5}\s*\])(?:\s*.{0,44})?$"
)

_TXT_ZERO_PAD_NUM_RE = re.compile(
    r"^0\d{1,4}(?:\s*[.．、:：—\-]\s*.{0,44}|\s+\S.{0,38}|\s*[.．、:：]?)$"
)

_TXT_DOT_NUM_RE = re.compile(
    r"^[1-9]\d{0,4}(?:\s*[.．、]\s*[^0-9\s，,。！？；].{0,36}|\s*[.．])$"
)

_TXT_VOLUME_ONLY_RE = _TXT_CN_VOLUME_PURE_RE

_ISBN_CLEAN_RE = re.compile(r"(?:97[89][-\s]?(?:\d[-\s]?){9}\d|(?:\d[-\s]?){9}[\dXx])")
_YEAR_RE = re.compile(r"\b(1[5-9]\d{2}|20\d{2})\b")


class EbookParseError(ValueError):
    """Structured parse error raised on malformed, hostile, or unsupported ebook inputs.

    Subclasses ``ValueError`` for 100% backward compatibility with callers catching ``ValueError``.
    """

    def __init__(
        self,
        message: str,
        *,
        code: str = "parse_error",
        format_name: str = "",
        detail: str = "",
        path: str = "",
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.format_name = format_name
        self.detail = detail or message
        self.path = path


class EbookCancelledError(EbookParseError):
    """Raised when a caller-supplied cancellation callback aborts ebook parsing."""

    def __init__(
        self,
        message: str = "电子书解析已取消",
        *,
        format_name: str = "",
        path: str = "",
    ) -> None:
        super().__init__(message, code="cancelled", format_name=format_name, detail=message, path=path)


def _check_cancel(
    cancel: Callable[[], bool] | None,
    *,
    format_name: str = "",
    path: str = "",
) -> None:
    if cancel is not None and cancel():
        raise EbookCancelledError("电子书解析已取消", format_name=format_name, path=path)


def _fail(
    msg: str,
    *,
    code: str = "parse_error",
    format_name: str = "",
    path: str = "",
) -> NoReturn:
    raise EbookParseError(
        f"电子书解析校验失败：{msg}",
        code=code,
        format_name=format_name,
        detail=msg,
        path=path,
    )


def _local_tag(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[1]
    if ":" in tag:
        return tag.rsplit(":", 1)[1]
    return tag


def _guess_image_mime(href: str, data: bytes = b"") -> str:
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith(b"BM"):
        return "image/bmp"
    guessed, _ = mimetypes.guess_type(href)
    if guessed and guessed.startswith("image/"):
        return guessed
    return "image/jpeg"


def _is_valid_image_bytes(data: bytes) -> bool:
    if len(data) < 8:
        return False
    return (
        data.startswith(b"\xff\xd8\xff")
        or data.startswith(b"\x89PNG\r\n\x1a\n")
        or data.startswith((b"GIF87a", b"GIF89a"))
        or (len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP")
        or data.startswith(b"BM")
    )


# ---------------------------------------------------------------------------
# Safe XML & ZIP helpers (XXE / ZipSlip / 500x ZipBomb / 128 MB member guards)
# ---------------------------------------------------------------------------


def _expat_security_preflight(
    body: bytes,
    *,
    max_nodes: int,
    max_depth: int,
    cancel: Callable[[], bool] | None = None,
    format_name: str = "",
    path: str = "",
) -> None:
    """Fast streaming Expat gate blocking DTD/ENTITY/XXE and excessive nesting before tree allocation."""
    ep = expat.ParserCreate()
    if hasattr(ep, "SetParamEntityParsing"):
        ep.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)

    depth = 0
    nodes = 0

    def _block_dtd(*_args: object) -> NoReturn:
        _fail("不接受 DTD 或实体声明 (XXE)", code="xml_xxe_blocked", format_name=format_name, path=path)

    def _block_external(*_args: object) -> NoReturn:
        _fail("不接受外部实体引用 (XXE)", code="xml_xxe_blocked", format_name=format_name, path=path)

    def _on_start(_name: str, _attrs: dict[str, str]) -> None:
        nonlocal depth, nodes
        depth += 1
        nodes += 1
        if depth > max_depth:
            _fail("XML 嵌套深度超过安全预算", code="xml_nesting_too_deep", format_name=format_name, path=path)
        if nodes > max_nodes:
            _fail("XML 节点数超过安全预算", code="xml_node_limit_exceeded", format_name=format_name, path=path)

    def _on_end(_name: str) -> None:
        nonlocal depth
        depth -= 1

    ep.StartDoctypeDeclHandler = _block_dtd
    ep.EntityDeclHandler = _block_dtd
    ep.UnparsedEntityDeclHandler = _block_dtd
    ep.NotationDeclHandler = _block_dtd
    ep.ExternalEntityRefHandler = _block_external
    ep.StartElementHandler = _on_start
    ep.EndElementHandler = _on_end

    try:
        total = len(body)
        for start in range(0, total, 16384):
            _check_cancel(cancel, format_name=format_name, path=path)
            end = min(total, start + 16384)
            ep.Parse(body[start:end], end >= total)
        if total == 0:
            ep.Parse(b"", True)
    except EbookParseError:
        raise
    except (expat.ExpatError, UnicodeError, LookupError) as exc:
        raise EbookParseError(
            "电子书解析校验失败：XML 结构无效",
            code="xml_malformed",
            format_name=format_name,
            detail="XML 结构无效",
            path=path,
        ) from exc


def _safe_parse_xml(
    body: bytes,
    *,
    max_bytes: int | None = None,
    max_nodes: int | None = None,
    max_depth: int | None = None,
    cancel: Callable[[], bool] | None = None,
    format_name: str = "",
    path: str = "",
) -> ET.Element:
    """Parse XML strictly via Expat pre-gate + XMLPullParser while blocking DTD/ENTITY XXE & deep nesting."""
    eff_max_bytes = MAX_OPF_XML_BYTES if max_bytes is None else max_bytes
    eff_max_nodes = MAX_XML_NODES if max_nodes is None else max_nodes
    eff_max_depth = MAX_XML_DEPTH if max_depth is None else max_depth

    if len(body) > eff_max_bytes:
        _fail("XML 大小超过安全预算", code="xml_too_large", format_name=format_name, path=path)
    no_nul = body.replace(b"\x00", b"")
    if _XXE_STRICT_RE.search(no_nul):
        _fail("不接受 DTD 或实体声明 (XXE)", code="xml_xxe_blocked", format_name=format_name, path=path)

    _expat_security_preflight(
        body,
        max_nodes=eff_max_nodes,
        max_depth=eff_max_depth,
        cancel=cancel,
        format_name=format_name,
        path=path,
    )

    parser = ET.XMLPullParser(events=("start", "end"))
    count = 0
    depth = 0
    root: ET.Element | None = None
    try:
        for start in range(0, len(body), 16384):
            _check_cancel(cancel, format_name=format_name, path=path)
            parser.feed(body[start:start + 16384])
            for event, elem in parser.read_events():
                if event == "start":
                    if root is None:
                        root = elem
                    count += 1
                    depth += 1
                    if depth > eff_max_depth:
                        _fail(
                            "XML 嵌套深度超过安全预算",
                            code="xml_nesting_too_deep",
                            format_name=format_name,
                            path=path,
                        )
                    if count > eff_max_nodes:
                        _fail(
                            "XML 节点数超过安全预算",
                            code="xml_node_limit_exceeded",
                            format_name=format_name,
                            path=path,
                        )
                else:
                    depth -= 1
        parser.close()
    except EbookParseError:
        raise
    except (ET.ParseError, UnicodeError, LookupError) as exc:
        raise EbookParseError(
            "电子书解析校验失败：XML 结构无效",
            code="xml_malformed",
            format_name=format_name,
            detail="XML 结构无效",
            path=path,
        ) from exc
    if root is None or depth != 0:
        _fail("XML 结构不完整", code="xml_malformed", format_name=format_name, path=path)
    return root


def _verify_xhtml_no_xxe(
    raw_bytes: bytes,
    *,
    format_name: str = "",
    path: str = "",
) -> None:
    """Reject XXE <!ENTITY or external/subset <!DOCTYPE in XHTML chapters and nav docs."""
    no_nul = raw_bytes.replace(b"\x00", b"")
    if _XXE_ENTITY_RE.search(no_nul):
        _fail("XHTML 含禁止的 ENTITY 实体声明 (XXE)", code="xml_xxe_blocked", format_name=format_name, path=path)
    if _DOCTYPE_START_RE.search(no_nul):
        if re.search(br"<!\s*DOCTYPE\b[^>\[]*\[", no_nul, re.IGNORECASE | re.DOTALL):
            _fail("XHTML 含禁止的内部 DTD 子集 (XXE)", code="xml_xxe_blocked", format_name=format_name, path=path)
        matched_any = False
        for match in _DOCTYPE_ANY_RE.finditer(no_nul):
            matched_any = True
            decl = match.group(0).strip()
            if not _SAFE_XHTML_DOCTYPE_RE.match(decl):
                _fail("XHTML 含不允许的外部 DOCTYPE 声明 (XXE)", code="xml_xxe_blocked", format_name=format_name, path=path)
        if not matched_any:
            _fail("XHTML 含不完整的 DOCTYPE 声明 (XXE)", code="xml_xxe_blocked", format_name=format_name, path=path)


def _validate_zip_member_path(
    name: str,
    *,
    format_name: str = "epub",
    path: str = "",
) -> str:
    """Validate ZIP member path against ZipSlip, drive prefixes, backslashes, and control chars."""
    if (
        not isinstance(name, str)
        or not name
        or len(name) > 1024
        or "\\" in name
        or name.startswith("/")
        or "//" in name
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in name)
        or re.match(r"^[A-Za-z]:", name)
    ):
        _fail("ZIP 成员路径无效或越界 (ZipSlip)", code="zip_path_traversal", format_name=format_name, path=path)
    trimmed = name[:-1] if name.endswith("/") else name
    parts = trimmed.split("/")
    if not trimmed or any(part in ("", ".", "..") for part in parts):
        _fail("ZIP 成员路径越界或含歧义 (ZipSlip)", code="zip_path_traversal", format_name=format_name, path=path)
    return "/".join(parts)


def _resolve_package_href(
    href: str,
    parent_dir: str = "",
    *,
    allow_fragment: bool = True,
    format_name: str = "epub",
    path: str = "",
) -> tuple[str, str]:
    """Resolve an EPUB-internal relative href into (normalized_package_path, fragment)."""
    if not isinstance(href, str) or not href.strip() or len(href) > 2048:
        _fail("EPUB 资源引用为空或超长", code="zip_path_traversal", format_name=format_name, path=path)
    cleaned = href.strip()
    parsed = urlsplit(cleaned)
    if parsed.scheme or parsed.netloc:
        _fail("EPUB 包内引用不允许外部协议或主机", code="zip_path_traversal", format_name=format_name, path=path)
    if not allow_fragment and parsed.fragment:
        _fail("EPUB 包引用不允许片段标识", code="zip_path_traversal", format_name=format_name, path=path)
    raw_path = parsed.path
    if not raw_path:
        return parent_dir, parsed.fragment
    if re.search(r"%(?![0-9a-fA-F]{2})", raw_path):
        _fail("EPUB 包路径百分号编码无效", code="zip_path_traversal", format_name=format_name, path=path)
    try:
        decoded = unquote(raw_path, errors="strict")
    except UnicodeError as exc:
        raise EbookParseError(
            "电子书解析校验失败：EPUB 包路径编码无效",
            code="zip_path_traversal",
            format_name=format_name,
            detail="EPUB 包路径编码无效",
            path=path,
        ) from exc
    if (
        not decoded
        or decoded.startswith("/")
        or "\\" in decoded
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in decoded)
        or re.match(r"^[A-Za-z]:", decoded)
    ):
        _fail("EPUB 包路径越界 (ZipSlip)", code="zip_path_traversal", format_name=format_name, path=path)
    joined = posixpath.normpath(posixpath.join(parent_dir, decoded)) if parent_dir else posixpath.normpath(decoded)
    if joined in ("", ".", "..") or joined.startswith("../") or joined.startswith("/"):
        _fail("EPUB 包路径越界 (ZipSlip)", code="zip_path_traversal", format_name=format_name, path=path)
    return joined, parsed.fragment


def _read_zip_member_bounded(
    archive: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    *,
    budget: int | None = None,
    cancel: Callable[[], bool] | None = None,
    format_name: str = "epub",
    path: str = "",
) -> bytes:
    """Read a ZIP member strictly in memory enforcing per-entry cap, budget, and 500x ratio."""
    member_cap = MAX_MEMBER_BYTES
    effective_cap = member_cap if budget is None else min(budget, member_cap)
    ratio_cap = max(1, info.compress_size) * MAX_COMPRESSION_RATIO
    if info.file_size < 0:
        _fail("ZIP 成员大小元数据无效", code="epub_corrupt", format_name=format_name, path=path)
    if info.file_size > ratio_cap:
        _fail("ZIP 成员压缩比超过 500x 安全上限 (ZIP 炸弹)", code="zip_bomb", format_name=format_name, path=path)
    if info.file_size > member_cap:
        _fail("ZIP 成员大小超过安全上限", code="zip_member_too_large", format_name=format_name, path=path)
    if info.file_size > effective_cap:
        _fail("ZIP 成员大小超过展开总预算", code="zip_total_too_large", format_name=format_name, path=path)
    hard_cap = min(effective_cap, ratio_cap, info.file_size)
    chunks: list[bytes] = []
    total = 0
    with archive.open(info) as handle:
        while True:
            _check_cancel(cancel, format_name=format_name, path=path)
            step = min(_READ_CHUNK, max(1, hard_cap - total + 1))
            chunk = handle.read(step)
            if not chunk:
                break
            total += len(chunk)
            if total > hard_cap:
                _fail("ZIP 成员实际解压字节数超过安全预算 (ZIP 炸弹)", code="zip_bomb", format_name=format_name, path=path)
            chunks.append(chunk)
    if total != info.file_size:
        _fail("ZIP 成员数据被截断", code="epub_truncated", format_name=format_name, path=path)
    return b"".join(chunks)


# ---------------------------------------------------------------------------
# Zero-XSS HTML Sanitizer
# ---------------------------------------------------------------------------


def _is_safe_anchor_href(raw_href: str) -> str | None:
    """Validate <a href>: block javascript:, vbscript:, data:, file:, and control obfuscation."""
    if not raw_href:
        return None
    trimmed = raw_href.strip()
    if not trimmed or len(trimmed) > 2048:
        return None
    compact = _CTRL_WS_RE.sub("", trimmed).lower()
    if compact.startswith(("javascript:", "vbscript:", "data:", "file:", "blob:", "about:")):
        return None
    parsed = urlsplit(trimmed)
    if parsed.scheme:
        if parsed.scheme.lower() not in ("http", "https", "mailto"):
            return None
        return trimmed
    if trimmed.startswith("//"):
        return None
    return trimmed


def _normalize_local_image_src(raw_src: str) -> str | None:
    """Keep ONLY package-local relative image paths; block external http(s)://, //, data:, etc."""
    if not raw_src:
        return None
    trimmed = raw_src.strip()
    if not trimmed or len(trimmed) > 2048:
        return None
    compact = _CTRL_WS_RE.sub("", trimmed).lower()
    if ":" in compact.split("/", 1)[0]:
        return None
    if trimmed.startswith(("//", "/", "\\")) or "\\" in trimmed:
        return None
    parsed = urlsplit(trimmed)
    if parsed.scheme or parsed.netloc:
        return None
    raw_path = unquote(parsed.path)
    if not raw_path or any(ord(c) < 32 or ord(c) == 127 for c in raw_path) or re.match(r"^[A-Za-z]:", raw_path):
        return None
    norm = posixpath.normpath(raw_path)
    if norm in ("", ".", "..") or norm.startswith("../") or norm.startswith("/"):
        return None
    return norm


class _ChapterHtmlSanitizer(HTMLParser):
    """Single-pass stdlib HTML sanitizer building clean XHTML/HTML and plain text."""

    def __init__(self, image_resolver: Callable[[str], str | None] | None = None) -> None:
        super().__init__(convert_charrefs=True)
        self._image_resolver = image_resolver
        self._html_out: list[str] = []
        self._text_out: list[str] = []
        self._open_tags: list[str] = []
        self._drop_stack: list[str] = []
        self._svg_depth = 0
        self._pre_depth = 0

    def _emit_image(self, attrs_dict: dict[str, str]) -> None:
        raw_src = (
            attrs_dict.get("src")
            or attrs_dict.get("xlink:href")
            or attrs_dict.get("l:href")
            or attrs_dict.get("href")
            or ""
        ).strip()
        if not raw_src:
            return
        compact = _CTRL_WS_RE.sub("", raw_src).lower()
        if compact.startswith(("http://", "https://", "//", "javascript:", "vbscript:", "data:", "file:")):
            return
        if self._image_resolver is not None:
            resolved = self._image_resolver(raw_src)
        else:
            resolved = _normalize_local_image_src(raw_src)
        if not resolved:
            return
        parts = [f'src="{html.escape(resolved, quote=True)}"']
        alt = (attrs_dict.get("alt") or "").strip()
        if alt:
            parts.append(f'alt="{html.escape(alt, quote=True)}"')
        title = (attrs_dict.get("title") or "").strip()
        if title:
            parts.append(f'title="{html.escape(title, quote=True)}"')
        self._html_out.append(f"<img {' '.join(parts)} />")

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = _local_tag(tag.lower())

        if self._drop_stack:
            if lower in _DROP_CONTENT_TAGS and lower not in _VOID_HTML_TAGS:
                self._drop_stack.append(lower)
            return

        if lower in _DROP_CONTENT_TAGS:
            if lower not in _VOID_HTML_TAGS:
                self._drop_stack.append(lower)
            return

        # Inside <svg>, suppress raw SVG markup/scripts while rescuing <image xlink:href="local.jpg"/>
        if lower == "svg":
            self._svg_depth += 1
            return
        if self._svg_depth > 0:
            if lower in ("img", "image"):
                attrs_map = {k.lower(): (v or "") for k, v in attrs if k}
                self._emit_image(attrs_map)
            return

        attrs_map = {}
        for key, val in attrs:
            if not key:
                continue
            k_low = key.lower()
            if k_low.startswith("on") or k_low in ("style", "srcdoc", "formaction"):
                continue
            attrs_map[k_low] = val or ""

        if lower in ("img", "image"):
            self._emit_image(attrs_map)
            return

        if lower in _ALLOWED_VOID_TAGS:
            if lower == "br":
                self._html_out.append("<br />")
                self._text_out.append("\n")
            elif lower == "hr":
                self._html_out.append("<hr />")
                self._text_out.append("\n\n")
            return

        if lower in _VOID_HTML_TAGS:
            return

        if lower not in _ALLOWED_TAGS:
            if lower in _PLAIN_BREAK_TAGS:
                self._text_out.append("\n")
            return

        if lower in _PLAIN_BREAK_TAGS:
            self._text_out.append("\n")
        if lower == "pre":
            self._pre_depth += 1

        clean_attrs: list[str] = []
        elem_id = attrs_map.get("id", "").strip()
        if elem_id and _SAFE_ID_RE.match(elem_id):
            clean_attrs.append(f'id="{html.escape(elem_id, quote=True)}"')

        if lower == "a":
            safe_href = _is_safe_anchor_href(attrs_map.get("href", ""))
            if safe_href:
                clean_attrs.append(f'href="{html.escape(safe_href, quote=True)}"')
        elif lower in ("td", "th"):
            for span_attr in ("colspan", "rowspan"):
                span_val = attrs_map.get(span_attr, "").strip()
                if span_val.isdigit() and 1 <= int(span_val) <= 50:
                    clean_attrs.append(f'{span_attr}="{span_val}"')

        attr_str = (" " + " ".join(clean_attrs)) if clean_attrs else ""
        self._html_out.append(f"<{lower}{attr_str}>")
        self._open_tags.append(lower)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = _local_tag(tag.lower())
        if self._drop_stack or lower in _DROP_CONTENT_TAGS:
            return
        if lower == "svg":
            return
        attrs_map = {
            k.lower(): (v or "")
            for k, v in attrs
            if k and not k.lower().startswith("on") and k.lower() not in ("style", "srcdoc", "formaction")
        }
        if lower in ("img", "image"):
            self._emit_image(attrs_map)
            return
        if self._svg_depth > 0:
            return
        if lower == "br":
            self._html_out.append("<br />")
            self._text_out.append("\n")
        elif lower == "hr":
            self._html_out.append("<hr />")
            self._text_out.append("\n\n")

    def handle_endtag(self, tag: str) -> None:
        lower = _local_tag(tag.lower())
        if self._drop_stack:
            if lower == self._drop_stack[-1]:
                self._drop_stack.pop()
            elif lower in self._drop_stack:
                while self._drop_stack and self._drop_stack[-1] != lower:
                    self._drop_stack.pop()
                if self._drop_stack:
                    self._drop_stack.pop()
            return

        if lower == "svg":
            if self._svg_depth > 0:
                self._svg_depth -= 1
            return
        if self._svg_depth > 0:
            return

        if lower in _VOID_HTML_TAGS or lower not in _ALLOWED_TAGS:
            if lower in _PLAIN_BREAK_TAGS:
                self._text_out.append("\n")
            return

        if lower in self._open_tags:
            while self._open_tags:
                top = self._open_tags.pop()
                self._html_out.append(f"</{top}>")
                if top == "pre" and self._pre_depth > 0:
                    self._pre_depth -= 1
                if top in _PLAIN_BREAK_TAGS:
                    self._text_out.append("\n")
                if top == lower:
                    break

    def handle_data(self, data: str) -> None:
        if self._drop_stack or self._svg_depth > 0 or not data:
            return
        self._html_out.append(html.escape(data, quote=False))
        if self._pre_depth > 0:
            self._text_out.append(data)
        else:
            collapsed = _HORIZ_WS_RE.sub(" ", data.replace("\r", " ").replace("\n", " "))
            self._text_out.append(collapsed)

    def finalize(self) -> tuple[str, str]:
        while self._open_tags:
            top = self._open_tags.pop()
            self._html_out.append(f"</{top}>")
            if top in _PLAIN_BREAK_TAGS:
                self._text_out.append("\n")
        clean_html = "".join(self._html_out).strip()
        raw_text = "".join(self._text_out)
        lines: list[str] = []
        for raw_line in raw_text.splitlines():
            stripped = raw_line.replace("\xa0", " ").strip()
            if stripped:
                lines.append(stripped)
        plain_text = "\n\n".join(lines)
        return clean_html, plain_text


def sanitize_chapter_html(
    raw_html: str,
    *,
    image_resolver: Callable[[str], str | None] | None = None,
) -> tuple[str, str]:
    """Sanitize untrusted chapter HTML to zero-XSS clean HTML and normalized plain text."""
    if not raw_html:
        return "", ""
    sanitizer = _ChapterHtmlSanitizer(image_resolver=image_resolver)
    sanitizer.feed(raw_html)
    sanitizer.close()
    return sanitizer.finalize()


def _paragraphs_to_html_and_blocks(
    title: str,
    paragraphs: list[str],
    *,
    include_heading: bool = False,
    heading_level: int = 2,
) -> tuple[str, list[BlockNode]]:
    html_parts: list[str] = []
    blocks: list[BlockNode] = []
    if include_heading and title.strip():
        lvl = max(1, min(3, heading_level))
        html_parts.append(f"<h{lvl}>{html.escape(title.strip())}</h{lvl}>")
        blocks.append(BlockNode(kind=f"h{lvl}", text=title.strip(), level=lvl))
    for para in paragraphs:
        cleaned = para.strip()
        if not cleaned:
            continue
        html_parts.append(f"<p>{html.escape(cleaned)}</p>")
        blocks.append(BlockNode(kind="p", text=cleaned))
    return "\n".join(html_parts), blocks


def _blocks_from_plain_text(plain_text: str) -> list[BlockNode]:
    if not plain_text:
        return []
    return [
        BlockNode(kind="p", text=line.strip())
        for line in plain_text.splitlines()
        if line.strip()
    ]


# ---------------------------------------------------------------------------
# Encoding Detection & TXT Parser / Chapter Splitter
# ---------------------------------------------------------------------------


def _normalize_decoded_text(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n").rstrip("\x1a")


def _count_pua_chars(text: str) -> int:
    return sum(1 for ch in text if 0xE000 <= ord(ch) <= 0xF8FF)


def decode_text_bytes(raw: bytes, *, declared_encoding: str = "") -> str:
    """Decode bytes via utf-8-sig -> utf-16 BOM -> gb18030 -> big5 -> safe fallback.

    Never raises an unhandled ``UnicodeDecodeError``.
    """
    if not raw:
        return ""

    if declared_encoding:
        try:
            return _normalize_decoded_text(raw.decode(declared_encoding))
        except (UnicodeDecodeError, LookupError):
            pass

    bom_utf32 = (b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")
    bom_utf16 = (b"\xff\xfe", b"\xfe\xff")
    if raw.startswith(bom_utf32):
        try:
            return _normalize_decoded_text(raw.decode("utf-32"))
        except UnicodeDecodeError:
            codec = "utf-32-le" if raw.startswith(b"\xff\xfe\x00\x00") else "utf-32-be"
            body = raw[4:]
            rem = len(body) % 4
            if rem:
                body = body[:-rem]
            return _normalize_decoded_text(body.decode(codec, errors="replace"))

    if raw.startswith(bom_utf16):
        try:
            return _normalize_decoded_text(raw.decode("utf-16"))
        except UnicodeDecodeError:
            codec = "utf-16-le" if raw.startswith(b"\xff\xfe") else "utf-16-be"
            body = raw[2:]
            if len(body) % 2:
                body = body[:-1]
            return _normalize_decoded_text(body.decode(codec, errors="replace"))

    # Non-BOM fallback chain: utf-8-sig -> gb18030 -> big5 -> charset_normalizer -> utf-8 replace
    try:
        return _normalize_decoded_text(raw.decode("utf-8-sig"))
    except UnicodeDecodeError:
        pass

    gb_text: str | None = None
    try:
        gb_text = raw.decode("gb18030")
    except UnicodeDecodeError:
        gb_text = None

    if gb_text is not None:
        gb_pua = _count_pua_chars(gb_text[:8192])
        if gb_pua == 0:
            return _normalize_decoded_text(gb_text)
        # Big5 punctuation/common chars decode into Private Use Area codepoints under gb18030;
        # prefer big5 when big5 decodes cleanly with strictly fewer PUA characters.
        try:
            b5_text = raw.decode("big5")
        except UnicodeDecodeError:
            return _normalize_decoded_text(gb_text)
        if _count_pua_chars(b5_text[:8192]) < gb_pua:
            return _normalize_decoded_text(b5_text)
        return _normalize_decoded_text(gb_text)

    try:
        return _normalize_decoded_text(raw.decode("big5"))
    except UnicodeDecodeError:
        pass

    try:
        from charset_normalizer import from_bytes

        best = from_bytes(raw).best()
        if best is not None:
            return _normalize_decoded_text(str(best))
    except (ImportError, ValueError, RuntimeError):
        pass

    return _normalize_decoded_text(raw.decode("utf-8", errors="replace"))


def _clean_txt_line(raw_line: str) -> str:
    return (
        raw_line.replace("\u3000", " ")
        .replace("\ufeff", "")
        .replace("\u200b", "")
        .strip()
    )


def _classify_txt_heading(line: str) -> tuple[str, str] | None:
    """Classify a single line as ('volume' | 'chapter' | 'section') heading, or None if prose."""
    stripped = _clean_txt_line(line)
    if not stripped or len(stripped) > 68:
        return None
    # Reject prose sentences containing Chinese full stops or trailing semicolons.
    if "。" in stripped or stripped.endswith(("；", ";")):
        return None
    probe = unicodedata.normalize("NFKC", stripped).strip()
    if not probe:
        return None

    if _TXT_CN_COMPOUND_VOL_CH_RE.match(stripped) or _TXT_CN_COMPOUND_VOL_CH_RE.match(probe):
        return stripped, "chapter"
    if _TXT_CN_VOLUME_PURE_RE.match(stripped) or _TXT_CN_VOLUME_PURE_RE.match(probe):
        return stripped, "volume"
    if _TXT_EN_VOLUME_PURE_RE.match(probe):
        return stripped, "volume"
    if _TXT_CN_SECTION_RE.match(stripped) or _TXT_CN_SECTION_RE.match(probe):
        return stripped, "section"
    if _TXT_EN_SECTION_RE.match(probe):
        return stripped, "section"
    if _TXT_CN_CHAPTER_RE.match(stripped) or _TXT_CN_CHAPTER_RE.match(probe):
        return stripped, "chapter"
    if _TXT_CN_SPECIAL_RE.match(stripped) or _TXT_CN_SPECIAL_RE.match(probe):
        return stripped, "chapter"
    if _TXT_EN_CHAPTER_RE.match(probe):
        return stripped, "chapter"
    if _TXT_BRACKET_NUM_RE.match(stripped) or _TXT_BRACKET_NUM_RE.match(probe):
        return stripped, "chapter"
    if _TXT_ZERO_PAD_NUM_RE.match(probe):
        return stripped, "chapter"
    if len(stripped) <= 40 and "，" not in stripped and "," not in stripped and _TXT_DOT_NUM_RE.match(probe):
        return stripped, "chapter"
    return None


def _match_txt_heading(line: str) -> tuple[str, int] | None:
    """Return (clean_heading, base_level) if line matches a Chinese, English, or numeric chapter heading."""
    hit = _classify_txt_heading(line)
    if hit is None:
        return None
    title, kind = hit
    base_lvl = 2 if kind == "section" else 1
    return title, base_lvl


def _split_long_paragraph(para: str, target: int = TXT_VIRTUAL_CHUNK_TARGET) -> list[str]:
    """Split a single giant paragraph without newlines at sentence punctuation near target."""
    if len(para) <= target + 1500:
        return [para]
    pieces: list[str] = []
    start = 0
    length = len(para)
    punct = "。！？；.!?;”」』）)"
    while start < length:
        if length - start <= target + 1000:
            pieces.append(para[start:].strip())
            break
        window_end = min(length, start + target + 800)
        window_min = min(length, start + max(1000, target - 1200))
        cut = -1
        for pos in range(window_end - 1, window_min - 1, -1):
            if para[pos] in punct:
                cut = pos + 1
                break
        if cut <= start:
            cut = min(length, start + target)
        chunk = para[start:cut].strip()
        if chunk:
            pieces.append(chunk)
        start = cut
    return [p for p in pieces if p]


def _chunk_paragraphs_by_budget(
    paragraphs: list[str],
    *,
    target_chars: int = TXT_VIRTUAL_CHUNK_TARGET,
    max_single_chars: int = TXT_LONG_CHAPTER_THRESHOLD,
) -> list[list[str]]:
    """Chunk paragraphs into ~target_chars virtual chapters when total exceeds max_single_chars."""
    clean_paras: list[str] = []
    total_chars = 0
    for raw_p in paragraphs:
        stripped = raw_p.strip()
        if not stripped:
            continue
        for sub_p in _split_long_paragraph(stripped, target=target_chars):
            clean_paras.append(sub_p)
            total_chars += len(sub_p)

    if not clean_paras:
        return []
    if total_chars <= max_single_chars:
        return [clean_paras]

    chunks: list[list[str]] = []
    current: list[str] = []
    current_len = 0
    for para in clean_paras:
        p_len = len(para)
        if current and current_len + p_len > target_chars and current_len >= target_chars // 2:
            chunks.append(current)
            current = [para]
            current_len = p_len
        else:
            current.append(para)
            current_len += p_len
            if current_len >= target_chars:
                chunks.append(current)
                current = []
                current_len = 0
    if current:
        chunks.append(current)
    return chunks


def _has_real_txt_prose(lines_list: list[str]) -> bool:
    return any(not re.fullmatch(r"[-=_*~—─·\s]{3,}", ln) for ln in lines_list if ln.strip())


def _emit_chunked_txt_sections(
    merged_sections: list[tuple[str, int, list[str]]],
    *,
    base_title: str,
) -> list[ChapterNode]:
    chapters: list[ChapterNode] = []
    for sec_title, sec_level, sec_paras in merged_sections:
        if not sec_paras:
            html_body, blocks = _paragraphs_to_html_and_blocks(
                sec_title,
                [],
                include_heading=True,
                heading_level=min(3, max(1, sec_level)),
            )
            chapters.append(
                ChapterNode(
                    index=len(chapters),
                    title=sec_title,
                    content_text="",
                    content_html=html_body,
                    level=sec_level,
                    blocks=blocks,
                )
            )
            continue

        para_chunks = _chunk_paragraphs_by_budget(
            sec_paras,
            target_chars=TXT_VIRTUAL_CHUNK_TARGET,
            max_single_chars=TXT_LONG_CHAPTER_THRESHOLD,
        )
        total_parts = len(para_chunks)
        for part_idx, chunk_paras in enumerate(para_chunks, start=1):
            part_title = sec_title if total_parts == 1 else f"{sec_title} ({part_idx})"
            plain_body = "\n\n".join(chunk_paras)
            html_body, blocks = _paragraphs_to_html_and_blocks(part_title, chunk_paras, include_heading=False)
            chapters.append(
                ChapterNode(
                    index=len(chapters),
                    title=part_title,
                    content_text=plain_body,
                    content_html=html_body,
                    level=sec_level,
                    blocks=blocks,
                )
            )

    if not chapters:
        chapters.append(ChapterNode(index=0, title=base_title, content_text="", content_html="", level=1))
    return chapters


def split_txt_chapters(text: str, *, fallback_title: str = "正文") -> list[ChapterNode]:
    """Split plain text into multi-level ChapterNodes by CN/EN/numeric headings and ~6,000-char soft chunking."""
    base_title = (fallback_title or "正文").strip() or "正文"
    if not text or not text.strip():
        return [ChapterNode(index=0, title=base_title, content_text="", content_html="", level=1)]

    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    raw_sections: list[tuple[str | None, str, list[str]]] = []
    current_heading: str | None = None
    current_kind = "chapter"
    current_lines: list[str] = []

    for raw_line in normalized.split("\n"):
        stripped = _clean_txt_line(raw_line)
        if not stripped:
            continue
        matched = _classify_txt_heading(stripped)
        if matched is not None:
            heading_text, heading_kind = matched
            if current_heading is not None or current_lines:
                raw_sections.append((current_heading, current_kind, current_lines))
            current_heading = heading_text
            current_kind = heading_kind
            current_lines = []
        else:
            current_lines.append(stripped)

    if current_heading is not None or current_lines:
        raw_sections.append((current_heading, current_kind, current_lines))

    # Filter duplicate TOC-only heading rows (empty or divider-only) if the exact heading reappears later with prose
    later_nonempty_titles = {
        title for title, _kind, lines in raw_sections if title is not None and _has_real_txt_prose(lines)
    }
    merged_sections: list[tuple[str, int, list[str]]] = []
    pending_volume_prefix = ""
    has_emitted_volume = False
    has_emitted_chapter = False

    for heading, kind, lines in raw_sections:
        if heading is None:
            if not _has_real_txt_prose(lines):
                continue
            preamble_title = "序言" if len(raw_sections) > 1 else base_title
            merged_sections.append((preamble_title, 1, lines))
            continue

        has_prose = _has_real_txt_prose(lines)
        if not has_prose:
            if heading in later_nonempty_titles:
                continue
            if not lines and kind == "volume":
                pending_volume_prefix = heading
                continue

        effective_title = f"{pending_volume_prefix} · {heading}" if pending_volume_prefix else heading
        had_pending_vol = bool(pending_volume_prefix)
        pending_volume_prefix = ""

        if kind == "volume":
            lvl = 1
            has_emitted_volume = True
            has_emitted_chapter = False
        elif kind == "section":
            if has_emitted_volume and has_emitted_chapter:
                lvl = 3
            elif has_emitted_volume or has_emitted_chapter:
                lvl = 2
            else:
                lvl = 1
        else:
            lvl = 2 if (has_emitted_volume and not had_pending_vol) else 1
            has_emitted_chapter = True

        merged_sections.append((effective_title, lvl, lines))

    if pending_volume_prefix and not merged_sections:
        merged_sections.append((pending_volume_prefix, 1, []))

    return _emit_chunked_txt_sections(merged_sections, base_title=base_title)


def reparse_txt_chapters(
    text: str,
    custom_pattern: str | re.Pattern[str] | None = None,
    *,
    fallback_title: str = "正文",
) -> list[ChapterNode]:
    """Re-split wild or abnormal TOC plain text using built-in multi-level rules or a custom regex.

    Always preserves safe ~6,000-char soft paragraph chunking when chapters or chapterless text exceed
    ``TXT_LONG_CHAPTER_THRESHOLD`` so large files never freeze the reader UI.
    """
    base_title = (fallback_title or "正文").strip() or "正文"
    if custom_pattern is None or (isinstance(custom_pattern, str) and not custom_pattern.strip()):
        return split_txt_chapters(text, fallback_title=base_title)

    if isinstance(custom_pattern, str):
        pat_str = custom_pattern.strip()
        if len(pat_str) > 512:
            _fail("自定义分章正则表达式超过长度上限", code="invalid_chapter_regex", format_name="txt")
        try:
            compiled = re.compile(pat_str)
        except re.error as exc:
            raise EbookParseError(
                f"电子书解析校验失败：自定义分章正则表达式无效 ({exc})",
                code="invalid_chapter_regex",
                format_name="txt",
                detail=str(exc),
            ) from exc
    elif isinstance(custom_pattern, re.Pattern):
        compiled = custom_pattern
    else:
        _fail("自定义分章规则类型无效", code="invalid_chapter_regex", format_name="txt")

    if not text or not text.strip():
        return [ChapterNode(index=0, title=base_title, content_text="", content_html="", level=1)]

    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    raw_sections: list[tuple[str | None, int, list[str]]] = []
    current_heading: str | None = None
    current_level = 1
    current_lines: list[str] = []

    for raw_line in normalized.split("\n"):
        stripped = _clean_txt_line(raw_line)
        if not stripped:
            continue
        m = compiled.match(stripped) if len(stripped) <= 120 else None
        if m is not None and m.group(0).strip():
            groups = m.groupdict()
            raw_title = (groups.get("title") or "").strip() if "title" in groups else ""
            heading_text = raw_title or stripped
            raw_lvl = (groups.get("level") or "").strip() if "level" in groups else ""
            heading_lvl = max(1, min(6, int(raw_lvl))) if raw_lvl.isdigit() else 1
            if current_heading is not None or current_lines:
                raw_sections.append((current_heading, current_level, current_lines))
            current_heading = heading_text
            current_level = heading_lvl
            current_lines = []
        else:
            current_lines.append(stripped)

    if current_heading is not None or current_lines:
        raw_sections.append((current_heading, current_level, current_lines))

    later_nonempty_titles = {
        title for title, _lvl, lines in raw_sections if title is not None and _has_real_txt_prose(lines)
    }
    merged_sections: list[tuple[str, int, list[str]]] = []
    for heading, lvl, lines in raw_sections:
        if heading is None:
            if not _has_real_txt_prose(lines):
                continue
            preamble_title = "序言" if len(raw_sections) > 1 else base_title
            merged_sections.append((preamble_title, 1, lines))
            continue
        if not _has_real_txt_prose(lines) and heading in later_nonempty_titles:
            continue
        merged_sections.append((heading, lvl, lines))

    if not merged_sections:
        all_lines = [_clean_txt_line(ln) for ln in normalized.split("\n") if _clean_txt_line(ln)]
        if all_lines:
            merged_sections.append((base_title, 1, all_lines))

    return _emit_chunked_txt_sections(merged_sections, base_title=base_title)


def reparse_book_chapters(
    doc: BookDocument,
    custom_pattern: str | re.Pattern[str] | None = None,
) -> BookDocument:
    """Reflow a TXT or monolithic image-free EPUB BookDocument's chapters via smart or custom regex rules."""
    if not doc.chapters or any("<img " in (ch.content_html or "") for ch in doc.chapters):
        return doc
    combined_parts: list[str] = []
    for ch in doc.chapters:
        body = (ch.content_text or "").strip()
        title = (ch.title or "").strip()
        if title and body and not body.startswith(title):
            if _classify_txt_heading(title) is not None:
                combined_parts.append(title)
        if body:
            combined_parts.append(body)
    joined = "\n\n".join(combined_parts)
    fallback = (doc.metadata.title or "正文").strip() or "正文"
    new_chapters = reparse_txt_chapters(joined, custom_pattern=custom_pattern, fallback_title=fallback)
    return BookDocument(metadata=doc.metadata, chapters=new_chapters, resources=dict(doc.resources))


def _validate_and_read_txt(file_path: Path, *, cancel: Callable[[], bool] | None = None) -> str:
    path_str = str(file_path)
    _check_cancel(cancel, format_name="txt", path=path_str)
    with file_path.open("rb") as stream:
        size = os.fstat(stream.fileno()).st_size
        if size <= 0 or size > MAX_TXT_FILE_BYTES:
            _fail(
                "文本文件为空或超过 128 MB 预算",
                code="txt_empty_or_oversize",
                format_name="txt",
                path=path_str,
            )
        sample = stream.read(_READ_CHUNK)
        _check_cancel(cancel, format_name="txt", path=path_str)

        allowed_ctrl = {9, 10, 12, 13, 26}
        bom16 = (b"\xff\xfe", b"\xfe\xff")
        bom32 = (b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")
        has_wide_bom = sample.startswith(bom32) or sample.startswith(bom16)

        if not has_wide_bom:
            # Non-wide plain text encodings (UTF-8, GB18030, Big5, ASCII, Shift-JIS, Latin-1)
            # never contain raw NUL or binary control bytes outside TAB/LF/FF/CR/SUB.
            if any(byte_val < 32 and byte_val not in allowed_ctrl for byte_val in sample):
                _fail(
                    "文件含二进制控制字节，不是可识别的纯文本",
                    code="txt_binary_content",
                    format_name="txt",
                    path=path_str,
                )

        # Decode bounded sample cleanly (handling multi-byte boundary splits without raising UnicodeError).
        sample_for_decode = sample
        if size > len(sample):
            # Trim up to 3 trailing bytes if the 64 KB window cut a multi-byte character.
            probe_encodings = (
                ("utf-32",) if sample.startswith(bom32)
                else ("utf-16",) if sample.startswith(bom16)
                else ("utf-8-sig", "gb18030", "big5")
            )
            trimmed_ok = False
            for enc in probe_encodings:
                for trim in range(4):
                    if len(sample) - trim <= 0:
                        continue
                    try:
                        sample[: len(sample) - trim].decode(enc)
                        sample_for_decode = sample[: len(sample) - trim]
                        trimmed_ok = True
                        break
                    except UnicodeError:
                        continue
                if trimmed_ok:
                    break

        sample_text = decode_text_bytes(sample_for_decode)
        if any(ord(ch) < 32 and ord(ch) not in allowed_ctrl for ch in sample_text):
            _fail(
                "文件含二进制控制字节，不是可识别的纯文本",
                code="txt_binary_content",
                format_name="txt",
                path=path_str,
            )
        if sample_text.strip():
            head_low = sample_text.lstrip()[:15].lower()
            if head_low.startswith(("<!doctype", "<html", "<?xml")):
                _fail(
                    "来源内容为 HTML/XML 网页而非纯文本文件",
                    code="txt_html_wrapper",
                    format_name="txt",
                    path=path_str,
                )
        stream.seek(0)
        full_raw = stream.read()

    _check_cancel(cancel, format_name="txt", path=path_str)
    decoded = decode_text_bytes(full_raw)
    if not decoded.strip():
        _fail("文本文件内容为空", code="txt_empty_or_oversize", format_name="txt", path=path_str)
    return decoded


def _parse_txt(file_path: Path, *, cancel: Callable[[], bool] | None = None) -> BookDocument:
    text = _validate_and_read_txt(file_path, cancel=cancel)
    _check_cancel(cancel)
    title = ""
    authors: tuple[str, ...] = ()
    head_lines = [ln.strip() for ln in text.splitlines()[:16] if ln.strip()]
    for idx, ln in enumerate(head_lines[:8]):
        if idx == 0:
            m_br = re.fullmatch(r"《([^《》]{1,80})》", ln)
            if m_br:
                title = m_br.group(1).strip()
                continue
        m_title = re.match(r"^(?:书名|名称)[：:]\s*(.{1,80})$", ln)
        if m_title and not title:
            title = m_title.group(1).strip().strip("《》")
            continue
        m_author = re.match(r"^作者[：:]\s*(.{1,80})$", ln)
        if m_author and not authors:
            raw_a = m_author.group(1).strip()
            if raw_a and raw_a != "佚名":
                authors = tuple(a.strip() for a in re.split(r"[,，、;；/]", raw_a) if a.strip())

    final_title = title or file_path.stem.strip() or "未命名文本"
    chapters = split_txt_chapters(text, fallback_title=final_title)
    meta = BookMetadata(
        title=final_title,
        authors=authors,
        language="zh",
        format_hint="txt",
        source_url=str(file_path),
    )
    return BookDocument(metadata=meta, chapters=chapters)


# ---------------------------------------------------------------------------
# EPUB 2 / 3 In-Memory Parser
# ---------------------------------------------------------------------------


@dataclass
class _ManifestEntry:
    item_id: str
    href: str
    resolved_path: str
    media_type: str
    properties: frozenset[str]


class _HtmlHeadAndHeadingExtractor(HTMLParser):
    """Extract <title>, <meta name=...>, <html lang=...>, and first body heading."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.lang: str = ""
        self.head_title: str = ""
        self.meta_author: str = ""
        self.meta_description: str = ""
        self.first_heading: str = ""
        self._in_title = False
        self._heading_tag = ""
        self._title_parts: list[str] = []
        self._heading_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = _local_tag(tag.lower())
        attrs_map = {k.lower(): (v or "") for k, v in attrs if k}
        if lower == "html" and not self.lang:
            self.lang = (attrs_map.get("lang") or attrs_map.get("xml:lang") or "").strip()
        elif lower == "title" and not self.head_title:
            self._in_title = True
            self._title_parts.clear()
        elif lower == "meta":
            name = attrs_map.get("name", "").strip().lower()
            content = attrs_map.get("content", "").strip()
            if name == "author" and content and not self.meta_author:
                self.meta_author = content
            elif name == "description" and content and not self.meta_description:
                self.meta_description = content
        elif lower in ("h1", "h2", "h3") and not self.first_heading and not self._heading_tag:
            self._heading_tag = lower
            self._heading_parts.clear()

    def handle_endtag(self, tag: str) -> None:
        lower = _local_tag(tag.lower())
        if lower == "title" and self._in_title:
            self._in_title = False
            self.head_title = " ".join("".join(self._title_parts).split()).strip()
        elif lower == self._heading_tag:
            self._heading_tag = ""
            candidate = " ".join("".join(self._heading_parts).split()).strip()
            if candidate:
                self.first_heading = candidate

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self._title_parts.append(data)
        elif self._heading_tag:
            self._heading_parts.append(data)


class _EpubNavTocParser(HTMLParser):
    """Extract (href, title, level) entries from EPUB 3 nav.xhtml <nav epub:type='toc'>."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.entries: list[tuple[str, str, int]] = []
        self._in_toc_nav = False
        self._any_nav_entries: list[tuple[str, str, int]] = []
        self._in_any_nav = False
        self._nav_depth = 0
        self._toc_nav_depth = 0
        self._ol_depth = 0
        self._current_href: str | None = None
        self._link_text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = _local_tag(tag.lower())
        attrs_map = {k.lower(): (v or "") for k, v in attrs if k}
        if lower == "nav":
            self._nav_depth += 1
            self._in_any_nav = True
            epub_type = (
                attrs_map.get("epub:type")
                or attrs_map.get("type")
                or attrs_map.get("role")
                or ""
            ).lower()
            if "toc" in epub_type.replace("doc-toc", "toc").split():
                self._in_toc_nav = True
                self._toc_nav_depth = self._nav_depth
        elif lower in ("ol", "ul") and self._in_any_nav:
            self._ol_depth += 1
        elif lower == "a" and self._in_any_nav and "href" in attrs_map:
            self._current_href = attrs_map["href"].strip()
            self._link_text.clear()

    def handle_endtag(self, tag: str) -> None:
        lower = _local_tag(tag.lower())
        if lower == "a" and self._current_href is not None:
            label = " ".join("".join(self._link_text).split()).strip()
            href = self._current_href
            self._current_href = None
            if label and href:
                lvl = max(1, min(6, self._ol_depth or 1))
                if self._in_toc_nav:
                    self.entries.append((href, label, lvl))
                elif self._in_any_nav:
                    self._any_nav_entries.append((href, label, lvl))
        elif lower in ("ol", "ul") and self._in_any_nav:
            if self._ol_depth > 0:
                self._ol_depth -= 1
        elif lower == "nav" and self._nav_depth > 0:
            if self._in_toc_nav and self._nav_depth == self._toc_nav_depth:
                self._in_toc_nav = False
                self._toc_nav_depth = 0
            self._nav_depth -= 1
            if self._nav_depth == 0:
                self._in_any_nav = False
                self._ol_depth = 0

    def handle_data(self, data: str) -> None:
        if self._current_href is not None:
            self._link_text.append(data)

    def resolved_entries(self) -> list[tuple[str, str, int]]:
        return self.entries if self.entries else self._any_nav_entries


def _decode_xml_or_html_bytes(raw: bytes) -> str:
    enc = ""
    m_xml = _XML_DECL_ENC_RE.search(raw[:256])
    if m_xml:
        enc = m_xml.group(1).decode("ascii", errors="ignore")
    else:
        m_meta = _HTML_META_CHARSET_RE.search(raw[:2048])
        if m_meta:
            enc = m_meta.group(1).decode("ascii", errors="ignore")
    return decode_text_bytes(raw, declared_encoding=enc)


def _validate_epub_encryption_xml(
    archive: zipfile.ZipFile,
    enc_info: zipfile.ZipInfo,
    *,
    cancel: Callable[[], bool] | None = None,
    path: str = "",
) -> None:
    """Allow standard IDPF/Adobe font obfuscation only; reject encrypted EPUB content."""
    root = _safe_parse_xml(
        _read_zip_member_bounded(archive, enc_info, budget=_ev.MAX_XML_BYTES, cancel=cancel, format_name="epub", path=path),
        max_bytes=_ev.MAX_XML_BYTES,
        cancel=cancel,
        format_name="epub",
        path=path,
    )
    if _local_tag(root.tag) != "encryption":
        _fail("EPUB encryption.xml 根元素无效", code="epub_corrupt", format_name="epub", path=path)
    for encrypted_data in root.iter():
        if _local_tag(encrypted_data.tag) == "EncryptionMethod":
            algo = (encrypted_data.get("Algorithm") or "").strip()
            if algo not in _FONT_OBFUSCATION_ALGOS:
                _fail("不支持受 DRM 或内容加密保护的 EPUB", code="epub_drm_protected", format_name="epub", path=path)


def _extract_isbn(candidates: list[str]) -> str:
    for item in candidates:
        low = item.strip()
        if low.lower().startswith("urn:isbn:"):
            val = low[9:].strip()
            if val:
                return val
        match = _ISBN_CLEAN_RE.search(low)
        if match:
            digits = re.sub(r"[-\s]", "", match.group(0))
            if len(digits) in (10, 13):
                return digits.upper()
    return ""


def _parse_ncx_toc(
    ncx_bytes: bytes,
    ncx_dir: str,
    toc_map: dict[str, tuple[str, int]],
    *,
    cancel: Callable[[], bool] | None = None,
    path: str = "",
) -> None:
    root = _safe_parse_xml(ncx_bytes, max_bytes=MAX_OPF_XML_BYTES, cancel=cancel, format_name="epub", path=path)
    nav_map: ET.Element | None = None
    for child in root:
        if _local_tag(child.tag) == "navMap":
            nav_map = child
            break
    if nav_map is None:
        return

    def _walk_points(parent: ET.Element, level: int) -> None:
        if level > MAX_XML_DEPTH:
            return
        for elem in parent:
            if _local_tag(elem.tag) != "navPoint":
                continue
            label_text = ""
            src_href = ""
            for sub in elem:
                sub_name = _local_tag(sub.tag)
                if sub_name == "navLabel":
                    for t_node in sub:
                        if _local_tag(t_node.tag) == "text" and (t_node.text or "").strip():
                            label_text = " ".join((t_node.text or "").split()).strip()
                            break
                elif sub_name == "content" and not src_href:
                    src_href = (sub.get("src") or "").strip()
            if label_text and src_href:
                try:
                    pkg_path, frag = _resolve_package_href(src_href, ncx_dir, allow_fragment=True)
                    if frag:
                        toc_map.setdefault(f"{pkg_path}#{frag}", (label_text, level))
                    toc_map.setdefault(pkg_path, (label_text, level))
                except ValueError:
                    pass
            _walk_points(elem, min(6, level + 1))

    _walk_points(nav_map, 1)


def _parse_nav_xhtml_toc(
    nav_bytes: bytes,
    nav_dir: str,
    toc_map: dict[str, tuple[str, int]],
    *,
    path: str = "",
) -> None:
    _verify_xhtml_no_xxe(nav_bytes, format_name="epub", path=path)
    nav_html = _decode_xml_or_html_bytes(nav_bytes)
    nav_parser = _EpubNavTocParser()
    nav_parser.feed(nav_html)
    nav_parser.close()
    for raw_href, label, level in nav_parser.resolved_entries():
        try:
            pkg_path, frag = _resolve_package_href(raw_href, nav_dir, allow_fragment=True)
        except ValueError:
            continue
        if frag:
            toc_map.setdefault(f"{pkg_path}#{frag}", (label, level))
        toc_map.setdefault(pkg_path, (label, level))


def _parse_epub(file_path: Path, *, cancel: Callable[[], bool] | None = None) -> BookDocument:
    """Parse an EPUB 2/3 archive strictly in memory without extracting any file to disk."""
    path_str = str(file_path)
    _check_cancel(cancel, format_name="epub", path=path_str)
    with file_path.open("rb") as stream:
        file_size = os.fstat(stream.fileno()).st_size
        if not 16 <= file_size <= MAX_FILE_BYTES:
            _fail("EPUB 文件为空或超过 512 MB 大小上限", code="epub_oversize_or_empty", format_name="epub", path=path_str)
        if stream.read(4) != b"PK\x03\x04":
            _fail("不是有效的 EPUB ZIP 容器", code="epub_invalid_zip", format_name="epub", path=path_str)
        stream.seek(0)

        try:
            with zipfile.ZipFile(stream) as archive:
                infos = archive.infolist()
                if not 1 <= len(infos) <= MAX_ENTRIES:
                    _fail("EPUB ZIP 成员数量超出允许范围", code="zip_too_many_entries", format_name="epub", path=path_str)

                members: dict[str, zipfile.ZipInfo] = {}
                folded_members: dict[str, tuple[str, zipfile.ZipInfo]] = {}
                prefixes: dict[str, tuple[str, bool]] = {}
                header_offsets: set[int] = set()
                total_expanded = 0

                for info in infos:
                    _check_cancel(cancel, format_name="epub", path=path_str)
                    if info.orig_filename != info.filename:
                        _fail(
                            "EPUB ZIP 原始成员名含非法控制字符",
                            code="zip_path_traversal",
                            format_name="epub",
                            path=path_str,
                        )
                    norm_name = _validate_zip_member_path(info.filename, format_name="epub", path=path_str)
                    folded = unicodedata.normalize("NFC", norm_name).casefold()
                    if folded in folded_members:
                        _fail("EPUB ZIP 存在重名成员冲突", code="epub_corrupt", format_name="epub", path=path_str)

                    parts = norm_name.split("/")
                    for idx in range(1, len(parts) + 1):
                        prefix = "/".join(parts[:idx])
                        canon = unicodedata.normalize("NFC", prefix).casefold()
                        is_dir_prefix = idx < len(parts) or info.is_dir()
                        ident = (prefix, is_dir_prefix)
                        if canon in prefixes and prefixes[canon] != ident:
                            _fail("EPUB ZIP 目录与文件路径冲突", code="epub_corrupt", format_name="epub", path=path_str)
                        prefixes[canon] = ident

                    if info.flag_bits & 1:
                        _fail("不支持受加密保护的 EPUB", code="epub_encrypted", format_name="epub", path=path_str)
                    if stat.S_ISLNK(info.external_attr >> 16):
                        _fail("EPUB ZIP 含非法符号链接成员", code="zip_path_traversal", format_name="epub", path=path_str)
                    if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                        _fail(
                            "EPUB ZIP 含不支持的压缩算法",
                            code="epub_unsupported_compression",
                            format_name="epub",
                            path=path_str,
                        )
                    if info.is_dir() and (info.file_size or info.CRC):
                        _fail("EPUB ZIP 目录成员不为空", code="epub_corrupt", format_name="epub", path=path_str)
                    if info.header_offset in header_offsets or info.header_offset < 0:
                        _fail(
                            "EPUB ZIP 存在重叠成员偏移 (ZIP 炸弹)",
                            code="zip_bomb",
                            format_name="epub",
                            path=path_str,
                        )
                    header_offsets.add(info.header_offset)
                    if info.file_size < 0 or info.compress_size < 0:
                        _fail("EPUB ZIP 成员大小元数据无效", code="epub_corrupt", format_name="epub", path=path_str)
                    if info.file_size > max(1, info.compress_size) * MAX_COMPRESSION_RATIO:
                        _fail(
                            "EPUB ZIP 成员压缩膨胀比超过 500x 安全上限 (ZIP 炸弹)",
                            code="zip_bomb",
                            format_name="epub",
                            path=path_str,
                        )
                    if info.file_size > MAX_MEMBER_BYTES:
                        _fail(
                            "EPUB ZIP 单个成员超过安全上限",
                            code="zip_member_too_large",
                            format_name="epub",
                            path=path_str,
                        )
                    total_expanded += info.file_size
                    if total_expanded > MAX_EXPANDED_BYTES:
                        _fail(
                            "EPUB ZIP 展开总大小超过安全预算",
                            code="zip_total_too_large",
                            format_name="epub",
                            path=path_str,
                        )

                    if not info.is_dir():
                        members[norm_name] = info
                        folded_members[folded] = (norm_name, info)
                    else:
                        folded_members[folded] = (norm_name, info)

                actual_bytes_read = 0

                def _read_bounded(info_obj: zipfile.ZipInfo, *, max_cap: int | None = None) -> bytes:
                    nonlocal actual_bytes_read
                    remaining = MAX_EXPANDED_BYTES - actual_bytes_read
                    if remaining < 0:
                        _fail(
                            "EPUB ZIP 展开总大小超过安全预算",
                            code="zip_total_too_large",
                            format_name="epub",
                            path=path_str,
                        )
                    effective = remaining if max_cap is None else min(max_cap, remaining)
                    data = _read_zip_member_bounded(
                        archive,
                        info_obj,
                        budget=effective,
                        cancel=cancel,
                        format_name="epub",
                        path=path_str,
                    )
                    actual_bytes_read += len(data)
                    if actual_bytes_read > MAX_EXPANDED_BYTES:
                        _fail(
                            "EPUB ZIP 实际展开总字节数超过安全预算",
                            code="zip_total_too_large",
                            format_name="epub",
                            path=path_str,
                        )
                    return data

                def _lookup_member(pkg_path: str) -> tuple[str, zipfile.ZipInfo] | None:
                    exact = members.get(pkg_path)
                    if exact is not None:
                        return pkg_path, exact
                    hit = folded_members.get(unicodedata.normalize("NFC", pkg_path).casefold())
                    if hit is not None and not hit[1].is_dir():
                        return hit
                    return None

                mime_hit = _lookup_member("mimetype")
                if mime_hit is not None:
                    mime_raw = _read_bounded(mime_hit[1], max_cap=64)
                    if mime_raw.strip() != b"application/epub+zip":
                        _fail(
                            "EPUB mimetype 声明不匹配 application/epub+zip",
                            code="epub_invalid_mimetype",
                            format_name="epub",
                            path=path_str,
                        )

                if _lookup_member("META-INF/rights.xml") is not None:
                    _fail(
                        "当前不支持带 DRM 授权限制的 EPUB",
                        code="epub_drm_protected",
                        format_name="epub",
                        path=path_str,
                    )
                enc_hit = _lookup_member("META-INF/encryption.xml")
                if enc_hit is not None:
                    _validate_epub_encryption_xml(archive, enc_hit[1], cancel=cancel, path=path_str)

                _SECURITY_CODES = frozenset({
                    "xml_xxe_blocked",
                    "xml_nesting_too_deep",
                    "xml_node_limit_exceeded",
                    "xml_too_large",
                    "zip_path_traversal",
                    "zip_bomb",
                    "zip_member_too_large",
                    "zip_total_too_large",
                    "cancelled",
                })

                def _extract_opf_sections(root_el: ET.Element) -> tuple[ET.Element | None, ET.Element | None, ET.Element | None]:
                    m_el: ET.Element | None = None
                    man_el: ET.Element | None = None
                    sp_el: ET.Element | None = None
                    for ch_el in root_el:
                        cname = _local_tag(ch_el.tag)
                        if cname == "metadata" and m_el is None:
                            m_el = ch_el
                        elif cname == "manifest" and man_el is None:
                            man_el = ch_el
                        elif cname == "spine" and sp_el is None:
                            sp_el = ch_el
                    return m_el, man_el, sp_el

                container_hit = _lookup_member("META-INF/container.xml")
                missing_container = container_hit is None
                declared_opf_hit: tuple[str, zipfile.ZipInfo] | None = None

                if container_hit is not None:
                    container_root = _safe_parse_xml(
                        _read_bounded(container_hit[1], max_cap=_ev.MAX_XML_BYTES),
                        max_bytes=_ev.MAX_XML_BYTES,
                        cancel=cancel,
                        format_name="epub",
                        path=path_str,
                    )
                    if _local_tag(container_root.tag) != "container":
                        _fail("EPUB container.xml 根元素无效", code="epub_invalid_container", format_name="epub", path=path_str)

                    opf_rel = ""
                    for elem in container_root.iter():
                        if _local_tag(elem.tag) == "rootfile":
                            full_path = (elem.get("full-path") or "").strip()
                            if full_path:
                                # Path-traversal or external URL in rootfile is ALWAYS rejected immediately (never falls back).
                                opf_rel, _ = _resolve_package_href(
                                    full_path,
                                    "",
                                    allow_fragment=False,
                                    format_name="epub",
                                    path=path_str,
                                )
                                break
                    if opf_rel:
                        declared_opf_hit = _lookup_member(opf_rel)

                opf_path = ""
                opf_root: ET.Element | None = None
                meta_el: ET.Element | None = None
                manifest_el: ET.Element | None = None
                spine_el: ET.Element | None = None

                if declared_opf_hit is not None:
                    opf_path, opf_info = declared_opf_hit
                    opf_root = _safe_parse_xml(
                        _read_bounded(opf_info, max_cap=MAX_OPF_XML_BYTES),
                        max_bytes=MAX_OPF_XML_BYTES,
                        cancel=cancel,
                        format_name="epub",
                        path=path_str,
                    )
                    if _local_tag(opf_root.tag) != "package":
                        _fail("EPUB OPF 根元素不是 package", code="epub_invalid_opf", format_name="epub", path=path_str)
                    meta_el, manifest_el, spine_el = _extract_opf_sections(opf_root)
                    if manifest_el is None or spine_el is None:
                        _fail("EPUB OPF 缺少 manifest 或 spine", code="epub_invalid_opf", format_name="epub", path=path_str)
                else:
                    # Safe fallback when META-INF/container.xml is missing or points to a misaligned OPF path:
                    # scan already-validated archive members for a valid .opf package (still enforcing XXE/XML gates).
                    opf_candidates = sorted(
                        ((m_path, m_info) for m_path, m_info in members.items() if m_path.lower().endswith(".opf")),
                        key=lambda item: (item[0].count("/"), item[0].lower()),
                    )[:8]
                    for cand_path, cand_info in opf_candidates:
                        try:
                            cand_root = _safe_parse_xml(
                                _read_bounded(cand_info, max_cap=MAX_OPF_XML_BYTES),
                                max_bytes=MAX_OPF_XML_BYTES,
                                cancel=cancel,
                                format_name="epub",
                                path=path_str,
                            )
                        except EbookParseError as exc:
                            if exc.code in _SECURITY_CODES:
                                raise
                            continue
                        if _local_tag(cand_root.tag) != "package":
                            continue
                        c_meta, c_manifest, c_spine = _extract_opf_sections(cand_root)
                        if c_manifest is not None and c_spine is not None:
                            opf_path = cand_path
                            opf_root = cand_root
                            meta_el, manifest_el, spine_el = c_meta, c_manifest, c_spine
                            break

                    if opf_root is None or manifest_el is None or spine_el is None:
                        if missing_container:
                            _fail(
                                "EPUB 缺少 META-INF/container.xml 且未找到可用的 OPF 包文件",
                                code="epub_missing_container",
                                format_name="epub",
                                path=path_str,
                            )
                        _fail(
                            "EPUB OPF 包文件不存在且未找到可用的回退 OPF",
                            code="epub_missing_opf",
                            format_name="epub",
                            path=path_str,
                        )

                opf_dir = posixpath.dirname(opf_path)

                # Parse OPF metadata
                titles: list[str] = []
                creators: list[str] = []
                languages: list[str] = []
                identifiers: list[str] = []
                descriptions: list[str] = []
                publishers: list[str] = []
                dates: list[str] = []
                subjects: list[str] = []
                meta_cover_ref = ""

                if meta_el is not None:
                    for node in meta_el:
                        n_tag = node.tag
                        local = _local_tag(n_tag)
                        val = ("".join(node.itertext()) or "").strip()
                        if n_tag.startswith(_DC_NS) or local in (
                            "title",
                            "creator",
                            "language",
                            "identifier",
                            "description",
                            "publisher",
                            "date",
                            "subject",
                        ):
                            if local == "title" and val:
                                titles.append(val)
                            elif local == "creator" and val:
                                creators.append(val)
                            elif local == "language" and val:
                                languages.append(val)
                            elif local == "identifier" and val:
                                identifiers.append(val)
                            elif local == "description" and val:
                                descriptions.append(val)
                            elif local == "publisher" and val:
                                publishers.append(val)
                            elif local == "date" and val:
                                dates.append(val)
                            elif local == "subject" and val:
                                subjects.append(val)
                        if local == "meta":
                            m_name = (node.get("name") or "").strip().lower()
                            m_content = (node.get("content") or "").strip()
                            if m_name == "cover" and m_content and not meta_cover_ref:
                                meta_cover_ref = m_content

                # Parse manifest
                manifest_by_id: dict[str, _ManifestEntry] = {}
                manifest_by_path: dict[str, _ManifestEntry] = {}
                for item in manifest_el:
                    if _local_tag(item.tag) != "item":
                        continue
                    item_id = (item.get("id") or "").strip()
                    href = (item.get("href") or "").strip()
                    media_type = (item.get("media-type") or "").strip().lower()
                    props = frozenset((item.get("properties") or "").split())
                    if not item_id or not href or item_id in manifest_by_id:
                        continue
                    parsed_href = urlsplit(href)
                    if parsed_href.scheme or parsed_href.netloc:
                        continue
                    try:
                        resolved, _ = _resolve_package_href(href, opf_dir, allow_fragment=True)
                    except ValueError:
                        continue
                    member_hit = _lookup_member(resolved)
                    if member_hit is None:
                        continue
                    actual_path = member_hit[0]
                    entry = _ManifestEntry(
                        item_id=item_id,
                        href=href,
                        resolved_path=actual_path,
                        media_type=media_type,
                        properties=props,
                    )
                    manifest_by_id[item_id] = entry
                    manifest_by_path.setdefault(actual_path, entry)

                # Resolve cover image bytes
                cover_entry: _ManifestEntry | None = None
                for entry in manifest_by_id.values():
                    if "cover-image" in entry.properties and entry.media_type.startswith("image/"):
                        cover_entry = entry
                        break
                if cover_entry is None and meta_cover_ref:
                    cand = manifest_by_id.get(meta_cover_ref)
                    if cand is not None and cand.media_type.startswith("image/"):
                        cover_entry = cand
                    else:
                        for entry in manifest_by_id.values():
                            if entry.media_type.startswith("image/") and (
                                entry.href == meta_cover_ref
                                or posixpath.basename(entry.resolved_path) == meta_cover_ref
                            ):
                                cover_entry = entry
                                break
                if cover_entry is None:
                    for entry in manifest_by_id.values():
                        if entry.media_type.startswith("image/") and (
                            "cover" in entry.item_id.lower()
                            or "cover" in posixpath.basename(entry.resolved_path).lower()
                        ):
                            cover_entry = entry
                            break

                cover_bytes = b""
                cover_mime = "image/jpeg"
                if cover_entry is not None:
                    cov_hit = _lookup_member(cover_entry.resolved_path)
                    if cov_hit is not None and cov_hit[1].file_size <= MAX_COVER_BYTES:
                        raw_cov = _read_bounded(cov_hit[1], max_cap=MAX_COVER_BYTES)
                        if raw_cov:
                            cover_bytes = raw_cov
                            cover_mime = (
                                cover_entry.media_type
                                if cover_entry.media_type.startswith("image/")
                                else _guess_image_mime(cover_entry.resolved_path, raw_cov)
                            )

                # Resolve TOC from EPUB 3 nav.xhtml and/or EPUB 2 toc.ncx
                toc_map: dict[str, tuple[str, int]] = {}
                for entry in manifest_by_id.values():
                    if "nav" in entry.properties:
                        nav_hit = _lookup_member(entry.resolved_path)
                        if nav_hit is not None:
                            nav_raw = _read_bounded(nav_hit[1], max_cap=MAX_OPF_XML_BYTES)
                            _parse_nav_xhtml_toc(
                                nav_raw,
                                posixpath.dirname(entry.resolved_path),
                                toc_map,
                                path=path_str,
                            )
                        break

                ncx_entry: _ManifestEntry | None = None
                spine_toc_id = (spine_el.get("toc") or "").strip()
                if spine_toc_id and spine_toc_id in manifest_by_id:
                    ncx_entry = manifest_by_id[spine_toc_id]
                if ncx_entry is None:
                    for entry in manifest_by_id.values():
                        if (
                            entry.media_type == "application/x-dtbncx+xml"
                            or entry.resolved_path.lower().endswith(".ncx")
                        ):
                            ncx_entry = entry
                            break
                if ncx_entry is not None:
                    ncx_hit = _lookup_member(ncx_entry.resolved_path)
                    if ncx_hit is not None:
                        ncx_raw = _read_bounded(ncx_hit[1], max_cap=MAX_OPF_XML_BYTES)
                        _parse_ncx_toc(
                            ncx_raw,
                            posixpath.dirname(ncx_entry.resolved_path),
                            toc_map,
                            cancel=cancel,
                            path=path_str,
                        )

                # Walk spine in reading order and collect referenced images (<= 64 MB budget)
                resources: dict[str, MediaResource] = {}
                zip_path_to_resource_href: dict[str, str] = {}
                image_bytes_used = 0
                chapters: list[ChapterNode] = []

                spine_idrefs = [
                    (node.get("idref") or "").strip()
                    for node in spine_el
                    if _local_tag(node.tag) == "itemref" and (node.get("idref") or "").strip()
                ]
                valid_spine_entries = [
                    manifest_by_id[idref]
                    for idref in spine_idrefs
                    if idref in manifest_by_id
                ]
                if not valid_spine_entries:
                    _fail("EPUB spine 阅读顺序无有效本地章节", code="epub_empty_spine", format_name="epub", path=path_str)

                def _make_resource_href(zip_member_path: str) -> str:
                    if opf_dir and zip_member_path.startswith(opf_dir + "/"):
                        cand = zip_member_path[len(opf_dir) + 1:]
                    else:
                        cand = zip_member_path
                    cand = posixpath.normpath(cand).lstrip("/")
                    if cand in ("", ".", "..") or cand.startswith("../"):
                        cand = f"images/res_{len(resources) + 1:04d}_{posixpath.basename(zip_member_path)}"
                    if cand in resources and zip_path_to_resource_href.get(zip_member_path) != cand:
                        cand = f"images/res_{len(resources) + 1:04d}_{posixpath.basename(zip_member_path)}"
                    return cand

                for entry in valid_spine_entries:
                    _check_cancel(cancel, format_name="epub", path=path_str)
                    if entry.media_type and not (
                        "html" in entry.media_type
                        or "xml" in entry.media_type
                    ):
                        continue
                    ch_hit = _lookup_member(entry.resolved_path)
                    if ch_hit is None:
                        continue
                    ch_zip_path, ch_info = ch_hit
                    ch_dir = posixpath.dirname(ch_zip_path)
                    raw_ch = _read_bounded(ch_info, max_cap=MAX_MEMBER_BYTES)
                    _verify_xhtml_no_xxe(raw_ch, format_name="epub", path=path_str)
                    decoded_ch = _decode_xml_or_html_bytes(raw_ch)

                    head_probe = _HtmlHeadAndHeadingExtractor()
                    head_probe.feed(decoded_ch)
                    head_probe.close()

                    def _resolve_chapter_img(raw_src: str, _ch_dir: str = ch_dir) -> str | None:
                        nonlocal image_bytes_used
                        try:
                            target_zip_path, _ = _resolve_package_href(raw_src, _ch_dir, allow_fragment=True)
                        except ValueError:
                            return None
                        img_hit = _lookup_member(target_zip_path)
                        if img_hit is None:
                            return None
                        actual_img_path, img_info = img_hit
                        existing_href = zip_path_to_resource_href.get(actual_img_path)
                        if existing_href is not None:
                            return existing_href
                        if img_info.file_size <= 0:
                            return None
                        if image_bytes_used + img_info.file_size > MAX_IMAGE_RESOURCE_BUDGET:
                            return None
                        img_data = _read_bounded(img_info, max_cap=MAX_IMAGE_RESOURCE_BUDGET - image_bytes_used)
                        m_entry = manifest_by_path.get(actual_img_path)
                        mime = (
                            m_entry.media_type
                            if (m_entry is not None and m_entry.media_type.startswith("image/"))
                            else _guess_image_mime(actual_img_path, img_data)
                        )
                        clean_href = _make_resource_href(actual_img_path)
                        media_id = m_entry.item_id if m_entry is not None else f"img_{len(resources) + 1:04d}"
                        resources[clean_href] = MediaResource(
                            media_id=media_id,
                            href=clean_href,
                            mime_type=mime,
                            data=img_data,
                        )
                        zip_path_to_resource_href[actual_img_path] = clean_href
                        image_bytes_used += len(img_data)
                        return clean_href

                    clean_html, plain_text = sanitize_chapter_html(
                        decoded_ch,
                        image_resolver=_resolve_chapter_img,
                    )

                    # Skip completely empty non-image wrapper spine items unless nothing else exists
                    if not plain_text.strip() and "<img " not in clean_html and len(valid_spine_entries) > 1:
                        continue

                    toc_hit = toc_map.get(ch_zip_path)
                    if toc_hit is None:
                        prefix = ch_zip_path + "#"
                        for k, v in toc_map.items():
                            if k.startswith(prefix):
                                toc_hit = v
                                break

                    if toc_hit is not None:
                        ch_title, ch_level = toc_hit
                    elif head_probe.first_heading:
                        ch_title, ch_level = head_probe.first_heading, 1
                    elif head_probe.head_title:
                        ch_title, ch_level = head_probe.head_title, 1
                    elif "<img " in clean_html and not plain_text.strip():
                        ch_title, ch_level = "封面与插图", 1
                    else:
                        ch_title, ch_level = f"第 {len(chapters) + 1} 章", 1

                    # If cover_bytes was still missing, rescue first image on cover spine item
                    if not cover_bytes and "cover" in posixpath.basename(ch_zip_path).lower():
                        m_first_src = re.search(r'<img\s+src="([^"]+)"', clean_html)
                        if m_first_src and m_first_src.group(1) in resources:
                            cov_res = resources[m_first_src.group(1)]
                            cover_bytes = cov_res.data
                            cover_mime = cov_res.mime_type

                    rel_href = (
                        ch_zip_path[len(opf_dir) + 1:]
                        if (opf_dir and ch_zip_path.startswith(opf_dir + "/"))
                        else ch_zip_path
                    )
                    reflowed_epub_nodes: list[ChapterNode] = []
                    if (
                        "<img " not in clean_html
                        and len(toc_map) <= 1
                        and len(valid_spine_entries) <= 2
                        and plain_text.strip()
                    ):
                        heading_hits = sum(
                            1
                            for raw_ln in plain_text.splitlines()
                            if _classify_txt_heading(raw_ln) is not None
                        )
                        if heading_hits >= 2:
                            reflowed_epub_nodes = split_txt_chapters(plain_text, fallback_title=ch_title)
                    if len(reflowed_epub_nodes) >= 2:
                        for sub_idx, sub_node in enumerate(reflowed_epub_nodes, start=1):
                            chapters.append(
                                ChapterNode(
                                    index=len(chapters),
                                    title=sub_node.title,
                                    content_text=sub_node.content_text,
                                    content_html=sub_node.content_html,
                                    level=sub_node.level,
                                    href=rel_href if sub_idx == 1 else f"{rel_href}#sec-{sub_idx}",
                                    blocks=sub_node.blocks,
                                )
                            )
                    else:
                        if toc_hit is None and not head_probe.first_heading and not head_probe.head_title:
                            for raw_ln in plain_text.splitlines()[:4]:
                                hit_h = _classify_txt_heading(raw_ln)
                                if hit_h is not None:
                                    ch_title = hit_h[0]
                                    ch_level = 2 if hit_h[1] == "section" else 1
                                    break
                        chapters.append(
                            ChapterNode(
                                index=len(chapters),
                                title=ch_title,
                                content_text=plain_text,
                                content_html=clean_html,
                                level=ch_level,
                                href=rel_href,
                                blocks=_blocks_from_plain_text(plain_text),
                            )
                        )

                if not chapters:
                    chapters.append(
                        ChapterNode(
                            index=0,
                            title=titles[0] if titles else (file_path.stem or "正文"),
                            content_text="",
                            content_html="",
                            level=1,
                        )
                    )

                raw_desc = descriptions[0] if descriptions else ""
                if "<" in raw_desc and ">" in raw_desc:
                    _, clean_desc = sanitize_chapter_html(raw_desc)
                else:
                    clean_desc = raw_desc.strip()

                pub_year = ""
                if dates:
                    m_yr = _YEAR_RE.search(dates[0])
                    pub_year = m_yr.group(1) if m_yr else dates[0].strip()[:10]

                category = normalize_category_key(" ".join(subjects)) if subjects else ""

                meta = BookMetadata(
                    title=titles[0] if titles else (file_path.stem or "未命名电子书"),
                    subtitle=titles[1] if len(titles) > 1 else "",
                    authors=tuple(creators),
                    isbn=_extract_isbn(identifiers),
                    language=(languages[0] if languages else "zh").strip() or "zh",
                    publisher=publishers[0] if publishers else "",
                    pub_year=pub_year,
                    category=category,
                    description=clean_desc,
                    source_url=str(file_path),
                    cover_bytes=cover_bytes,
                    cover_mime=cover_mime,
                    format_hint="epub",
                )
                return BookDocument(metadata=meta, chapters=chapters, resources=resources)

        except EbookParseError:
            raise
        except (
            zipfile.BadZipFile,
            zipfile.LargeZipFile,
            NotImplementedError,
            RuntimeError,
            EOFError,
            zlib.error,
        ) as exc:
            raise EbookParseError(
                "电子书解析校验失败：EPUB ZIP 结构或压缩流损坏",
                code="epub_corrupt_zip",
                format_name="epub",
                detail="EPUB ZIP 结构或压缩流损坏",
                path=path_str,
            ) from exc


# ---------------------------------------------------------------------------
# FictionBook 2.0 (.fb2) Safe XML Parser
# ---------------------------------------------------------------------------


def _fb2_href_attr(elem: ET.Element) -> str:
    for key in _XLINK_HREF_KEYS:
        val = elem.get(key)
        if val:
            return val.strip()
    for attr_k, attr_v in elem.attrib.items():
        if _local_tag(attr_k) == "href" and attr_v:
            return attr_v.strip()
    return ""


def _fb2_inline_to_html(
    elem: ET.Element,
    binary_href_map: dict[str, str],
    *,
    _depth: int = 0,
) -> str:
    if _depth > MAX_XML_DEPTH:
        _fail("FB2 内联标签嵌套深度超过安全预算", code="xml_nesting_too_deep", format_name="fb2")
    parts: list[str] = []
    if elem.text:
        parts.append(html.escape(elem.text, quote=False))
    for child in elem:
        cname = _local_tag(child.tag)
        if cname == "strong":
            parts.append(f"<strong>{_fb2_inline_to_html(child, binary_href_map, _depth=_depth + 1)}</strong>")
        elif cname == "emphasis":
            parts.append(f"<em>{_fb2_inline_to_html(child, binary_href_map, _depth=_depth + 1)}</em>")
        elif cname == "code":
            parts.append(f"<code>{_fb2_inline_to_html(child, binary_href_map, _depth=_depth + 1)}</code>")
        elif cname == "strikethrough":
            parts.append(f"<del>{_fb2_inline_to_html(child, binary_href_map, _depth=_depth + 1)}</del>")
        elif cname in ("sub", "sup"):
            parts.append(f"<{cname}>{_fb2_inline_to_html(child, binary_href_map, _depth=_depth + 1)}</{cname}>")
        elif cname == "a":
            href = _fb2_href_attr(child)
            safe_href = _is_safe_anchor_href(href)
            inner = _fb2_inline_to_html(child, binary_href_map, _depth=_depth + 1)
            if safe_href:
                parts.append(f'<a href="{html.escape(safe_href, quote=True)}">{inner}</a>')
            else:
                parts.append(inner)
        elif cname == "image":
            ref = _fb2_href_attr(child).lstrip("#")
            mapped = binary_href_map.get(ref)
            if mapped:
                parts.append(f'<img src="{html.escape(mapped, quote=True)}" />')
        else:
            parts.append(_fb2_inline_to_html(child, binary_href_map, _depth=_depth + 1))
        if child.tail:
            parts.append(html.escape(child.tail, quote=False))
    return "".join(parts)


def _fb2_blocks_to_html(
    nodes: list[ET.Element],
    binary_href_map: dict[str, str],
    *,
    _depth: int = 0,
) -> str:
    if _depth > MAX_XML_DEPTH:
        _fail("FB2 块级元素嵌套深度超过安全预算", code="xml_nesting_too_deep", format_name="fb2")
    out: list[str] = []
    for node in nodes:
        name = _local_tag(node.tag)
        if name == "p":
            out.append(f"<p>{_fb2_inline_to_html(node, binary_href_map, _depth=_depth + 1)}</p>")
        elif name == "subtitle":
            out.append(f"<h3>{_fb2_inline_to_html(node, binary_href_map, _depth=_depth + 1)}</h3>")
        elif name == "empty-line":
            out.append("<br />")
        elif name in ("epigraph", "cite"):
            inner = _fb2_blocks_to_html(list(node), binary_href_map, _depth=_depth + 1)
            if not inner and (node.text or "").strip():
                inner = f"<p>{html.escape((node.text or '').strip())}</p>"
            if inner:
                out.append(f"<blockquote>{inner}</blockquote>")
        elif name == "poem":
            stanza_lines: list[str] = []
            for sub in node:
                sname = _local_tag(sub.tag)
                if sname == "stanza":
                    verses = [
                        _fb2_inline_to_html(v, binary_href_map, _depth=_depth + 1)
                        for v in sub
                        if _local_tag(v.tag) == "v"
                    ]
                    if verses:
                        stanza_lines.append("<p>" + "<br />".join(verses) + "</p>")
                elif sname == "v":
                    stanza_lines.append(f"<p>{_fb2_inline_to_html(sub, binary_href_map, _depth=_depth + 1)}</p>")
            if stanza_lines:
                out.append("<blockquote>" + "".join(stanza_lines) + "</blockquote>")
        elif name == "image":
            ref = _fb2_href_attr(node).lstrip("#")
            mapped = binary_href_map.get(ref)
            if mapped:
                out.append(f'<p><img src="{html.escape(mapped, quote=True)}" /></p>')
        elif name == "table":
            rows_html: list[str] = []
            for tr in node:
                if _local_tag(tr.tag) != "tr":
                    continue
                cells: list[str] = []
                for cell in tr:
                    ctag = _local_tag(cell.tag)
                    if ctag in ("td", "th"):
                        cells.append(f"<{ctag}>{_fb2_inline_to_html(cell, binary_href_map, _depth=_depth + 1)}</{ctag}>")
                if cells:
                    rows_html.append("<tr>" + "".join(cells) + "</tr>")
            if rows_html:
                out.append("<table>" + "".join(rows_html) + "</table>")
        elif name not in ("title", "section"):
            text_val = " ".join("".join(node.itertext()).split()).strip()
            if text_val:
                out.append(f"<p>{html.escape(text_val)}</p>")
    return "\n".join(out)


def _parse_fb2(file_path: Path, *, cancel: Callable[[], bool] | None = None) -> BookDocument:
    path_str = str(file_path)
    _check_cancel(cancel, format_name="fb2", path=path_str)
    with file_path.open("rb") as stream:
        size = os.fstat(stream.fileno()).st_size
        if not 16 <= size <= MAX_FB2_XML_BYTES:
            _fail("FB2 文件为空或超过 128 MB 安全预算", code="fb2_oversize_or_empty", format_name="fb2", path=path_str)
        raw = stream.read()

    root = _safe_parse_xml(
        raw,
        max_bytes=MAX_FB2_XML_BYTES,
        max_nodes=MAX_FB2_XML_NODES,
        max_depth=MAX_XML_DEPTH,
        cancel=cancel,
        format_name="fb2",
        path=path_str,
    )
    if _local_tag(root.tag) != "FictionBook":
        _fail("FB2 根元素不是 FictionBook", code="fb2_invalid_root", format_name="fb2", path=path_str)

    # Collect <binary> base64 images within 64 MB budget
    binaries: dict[str, tuple[str, bytes]] = {}
    binary_href_map: dict[str, str] = {}
    resources: dict[str, MediaResource] = {}
    image_bytes_used = 0

    for child in root:
        if _local_tag(child.tag) != "binary":
            continue
        _check_cancel(cancel)
        bin_id = (child.get("id") or "").strip()
        if not bin_id:
            continue
        b64_text = ("".join(child.itertext()) or "").strip()
        if not b64_text:
            continue
        try:
            decoded_bin = base64.b64decode(b64_text, validate=False)
        except ValueError:
            continue
        if not decoded_bin or image_bytes_used + len(decoded_bin) > MAX_IMAGE_RESOURCE_BUDGET:
            continue
        content_type = (child.get("content-type") or "").strip().lower()
        if not content_type.startswith("image/"):
            content_type = _guess_image_mime(bin_id, decoded_bin)
        safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", posixpath.basename(bin_id)) or f"bin_{len(resources) + 1:04d}.jpg"
        if "." not in safe_name:
            ext_map = {"image/png": ".png", "image/gif": ".gif", "image/webp": ".webp"}
            safe_name += ext_map.get(content_type, ".jpg")
        res_href = f"images/{safe_name}"
        if res_href in resources:
            res_href = f"images/{len(resources) + 1:04d}_{safe_name}"
        binaries[bin_id] = (content_type, decoded_bin)
        binary_href_map[bin_id] = res_href
        resources[res_href] = MediaResource(
            media_id=bin_id,
            href=res_href,
            mime_type=content_type,
            data=decoded_bin,
        )
        image_bytes_used += len(decoded_bin)

    # Extract <description> -> <title-info> and <publish-info>
    book_title = ""
    authors: list[str] = []
    genres: list[str] = []
    lang = "zh"
    description = ""
    pub_year = ""
    publisher = ""
    isbn = ""
    cover_ref_id = ""

    for child in root:
        if _local_tag(child.tag) != "description":
            continue
        for desc_sub in child:
            sub_name = _local_tag(desc_sub.tag)
            if sub_name == "title-info":
                for item in desc_sub:
                    iname = _local_tag(item.tag)
                    if iname == "book-title":
                        val = " ".join("".join(item.itertext()).split()).strip()
                        if val and not book_title:
                            book_title = val
                    elif iname == "author":
                        name_parts: list[str] = []
                        nickname = ""
                        for apart in item:
                            ap_name = _local_tag(apart.tag)
                            ap_val = " ".join("".join(apart.itertext()).split()).strip()
                            if ap_name in ("first-name", "middle-name", "last-name") and ap_val:
                                name_parts.append(ap_val)
                            elif ap_name == "nickname" and ap_val:
                                nickname = ap_val
                        full_author = " ".join(name_parts).strip() or nickname
                        if full_author:
                            authors.append(full_author)
                    elif iname == "genre":
                        g_val = " ".join("".join(item.itertext()).split()).strip()
                        if g_val:
                            genres.append(g_val)
                    elif iname == "lang":
                        l_val = " ".join("".join(item.itertext()).split()).strip()
                        if l_val:
                            lang = l_val
                    elif iname == "annotation":
                        ann_paras = [
                            " ".join("".join(p.itertext()).split()).strip()
                            for p in item
                            if " ".join("".join(p.itertext()).split()).strip()
                        ]
                        description = "\n".join(ann_paras) if ann_paras else " ".join("".join(item.itertext()).split())
                    elif iname == "date" and not pub_year:
                        d_val = (item.get("value") or "".join(item.itertext()) or "").strip()
                        m_yr = _YEAR_RE.search(d_val)
                        pub_year = m_yr.group(1) if m_yr else d_val[:10]
                    elif iname == "coverpage" and not cover_ref_id:
                        for img_el in item.iter():
                            if _local_tag(img_el.tag) == "image":
                                href = _fb2_href_attr(img_el).lstrip("#")
                                if href:
                                    cover_ref_id = href
                                    break
            elif sub_name == "publish-info":
                for item in desc_sub:
                    iname = _local_tag(item.tag)
                    ival = " ".join("".join(item.itertext()).split()).strip()
                    if iname == "publisher" and ival and not publisher:
                        publisher = ival
                    elif iname == "isbn" and ival and not isbn:
                        isbn = _extract_isbn([ival]) or ival
                    elif iname == "year" and ival and not pub_year:
                        m_yr = _YEAR_RE.search(ival)
                        pub_year = m_yr.group(1) if m_yr else ival[:10]

    cover_bytes = b""
    cover_mime = "image/jpeg"
    if cover_ref_id and cover_ref_id in binaries:
        cover_mime, cover_bytes = binaries[cover_ref_id]
    else:
        for b_id, (b_mime, b_data) in binaries.items():
            if "cover" in b_id.lower():
                cover_mime, cover_bytes = b_mime, b_data
                break

    # Walk <body>/<section> chapters
    chapters: list[ChapterNode] = []
    valid_res_hrefs = set(resources)

    def _fb2_img_resolver(src: str) -> str | None:
        return src if src in valid_res_hrefs else None

    def _walk_section(sec: ET.Element, level: int, inherited_prefix: str = "") -> None:
        _check_cancel(cancel, format_name="fb2", path=path_str)
        if level > MAX_XML_DEPTH:
            _fail("FB2 章节嵌套深度超过安全预算", code="xml_nesting_too_deep", format_name="fb2", path=path_str)
        sec_title = ""
        direct_blocks: list[ET.Element] = []
        child_sections: list[ET.Element] = []
        for node in sec:
            n_name = _local_tag(node.tag)
            if n_name == "title" and not sec_title:
                t_lines = [
                    " ".join("".join(p.itertext()).split()).strip()
                    for p in node
                    if " ".join("".join(p.itertext()).split()).strip()
                ]
                sec_title = " · ".join(t_lines) if t_lines else " ".join("".join(node.itertext()).split()).strip()
            elif n_name == "section":
                child_sections.append(node)
            else:
                direct_blocks.append(node)

        display_title = (
            f"{inherited_prefix} · {sec_title}"
            if (inherited_prefix and sec_title)
            else (sec_title or inherited_prefix)
        )

        if direct_blocks or not child_sections:
            raw_sec_html = _fb2_blocks_to_html(direct_blocks, binary_href_map)
            clean_html, plain_text = sanitize_chapter_html(raw_sec_html, image_resolver=_fb2_img_resolver)
            final_title = display_title or f"第 {len(chapters) + 1} 章"
            if clean_html or plain_text or not child_sections:
                chapters.append(
                    ChapterNode(
                        index=len(chapters),
                        title=final_title,
                        content_text=plain_text,
                        content_html=clean_html,
                        level=min(6, level),
                        blocks=_blocks_from_plain_text(plain_text),
                    )
                )
            next_prefix = ""
        else:
            next_prefix = display_title

        for sub_sec in child_sections:
            _walk_section(sub_sec, level + 1, next_prefix)
            next_prefix = ""

    for child in root:
        if _local_tag(child.tag) != "body":
            continue
        body_name = (child.get("name") or "").strip().lower()
        sub_sections = [n for n in child if _local_tag(n.tag) == "section"]
        direct_body_blocks = [n for n in child if _local_tag(n.tag) not in ("section", "title")]
        if direct_body_blocks:
            raw_b_html = _fb2_blocks_to_html(direct_body_blocks, binary_href_map)
            c_html, p_text = sanitize_chapter_html(raw_b_html, image_resolver=_fb2_img_resolver)
            if c_html or p_text:
                b_title = "注释" if body_name in ("notes", "comments") else (book_title or "导言")
                chapters.append(
                    ChapterNode(
                        index=len(chapters),
                        title=b_title,
                        content_text=p_text,
                        content_html=c_html,
                        level=1,
                        blocks=_blocks_from_plain_text(p_text),
                    )
                )
        for sec in sub_sections:
            _walk_section(sec, 1)

    if not chapters:
        chapters.append(
            ChapterNode(
                index=0,
                title=book_title or file_path.stem or "正文",
                content_text="",
                content_html="",
                level=1,
            )
        )

    meta = BookMetadata(
        title=book_title or file_path.stem or "未命名电子书",
        authors=tuple(authors),
        isbn=isbn,
        language=lang or "zh",
        publisher=publisher,
        pub_year=pub_year,
        category=normalize_category_key(" ".join(genres)) if genres else "",
        description=description.strip(),
        source_url=str(file_path),
        cover_bytes=cover_bytes,
        cover_mime=cover_mime,
        format_hint="fb2",
    )
    return BookDocument(metadata=meta, chapters=chapters, resources=resources)


# ---------------------------------------------------------------------------
# Markdown (.md / .markdown) Parser (YAML Frontmatter + GFM -> Sanitized HTML)
# ---------------------------------------------------------------------------

_MD_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})(.*)$")
_MD_ATX_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_MD_HR_RE = re.compile(r"^\s*(?:-\s*-\s*-[-\s]*|\*\s*\*\s*\*[\*\s]*|_\s*_\s*_[_\s]*)$")
_MD_UL_RE = re.compile(r"^\s*[-*+]\s+(.+)$")
_MD_OL_RE = re.compile(r"^\s*\d+[.)]\s+(.+)$")
_MD_TABLE_SEP_RE = re.compile(r"^\s*\|?(?:\s*:?-{3,}:?\s*\|)+\s*:?-{3,}:?\s*\|?\s*$")


def _unquote_yaml_scalar(val: str) -> str:
    s = val.strip()
    if len(s) >= 2 and ((s[0] == '"' and s[-1] == '"') or (s[0] == "'" and s[-1] == "'")):
        inner = s[1:-1]
        if s[0] == '"':
            inner = inner.replace('\\"', '"').replace("\\\\", "\\")
        return inner.strip()
    return s


def _extract_yaml_frontmatter(text: str) -> tuple[dict[str, object], str]:
    """Safely parse simple YAML frontmatter without executing arbitrary YAML tags."""
    if not text.startswith("---"):
        return {}, text
    lines = text.split("\n")
    if lines[0].strip() != "---":
        return {}, text
    end_idx = -1
    for idx in range(1, min(len(lines), 120)):
        if lines[idx].strip() in ("---", "..."):
            end_idx = idx
            break
    if end_idx < 0:
        return {}, text

    fm: dict[str, object] = {}
    current_list_key = ""
    for raw_line in lines[1:end_idx]:
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("- ") and current_list_key:
            item_val = _unquote_yaml_scalar(stripped[2:])
            if item_val:
                existing = fm.get(current_list_key)
                if isinstance(existing, list):
                    existing.append(item_val)
            continue
        if ":" not in raw_line:
            current_list_key = ""
            continue
        key_part, val_part = raw_line.split(":", 1)
        key = key_part.strip().lower()
        val_str = val_part.strip()
        if not key:
            current_list_key = ""
            continue
        if not val_str:
            fm[key] = []
            current_list_key = key
        elif val_str.startswith("[") and val_str.endswith("]"):
            inner = val_str[1:-1].strip()
            items = [_unquote_yaml_scalar(part) for part in inner.split(",") if _unquote_yaml_scalar(part)]
            fm[key] = items
            current_list_key = ""
        else:
            fm[key] = _unquote_yaml_scalar(val_str)
            current_list_key = ""

    remaining = "\n".join(lines[end_idx + 1:])
    return fm, remaining


def _render_md_inline(text: str) -> str:
    """Convert inline GFM spans (code, images, links, bold, italic, del) safely to HTML."""
    code_tokens: list[str] = []

    def _stash_code(match: re.Match[str]) -> str:
        idx = len(code_tokens)
        code_tokens.append(f"<code>{html.escape(match.group(2), quote=False)}</code>")
        return f"\x00CODE{idx}\x00"

    working = re.sub(r"(`+)([^`]+?)\1", _stash_code, text)
    working = html.escape(working, quote=False)

    # Images: ![alt](src)
    def _repl_img(match: re.Match[str]) -> str:
        alt = html.unescape(match.group(1)).strip()
        src = html.unescape(match.group(2)).strip().split()[0] if match.group(2).strip() else ""
        return f'<img src="{html.escape(src, quote=True)}" alt="{html.escape(alt, quote=True)}" />'

    working = re.sub(r"!\[([^\]]*)\]\(([^)]+)\)", _repl_img, working)

    # Links: [label](href)
    def _repl_link(match: re.Match[str]) -> str:
        label = match.group(1)
        href = html.unescape(match.group(2)).strip().split()[0] if match.group(2).strip() else ""
        safe = _is_safe_anchor_href(href)
        if safe:
            return f'<a href="{html.escape(safe, quote=True)}">{label}</a>'
        return label

    working = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", _repl_link, working)

    # Bold + italic, bold, italic, strikethrough
    working = re.sub(r"\*\*\*(.+?)\*\*\*", r"<strong><em>\1</em></strong>", working)
    working = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", working)
    working = re.sub(r"__(.+?)__", r"<strong>\1</strong>", working)
    working = re.sub(r"~~(.+?)~~", r"<del>\1</del>", working)
    working = re.sub(r"(?<!\*)\*(?!\s)(.+?)(?<!\s)\*(?!\*)", r"<em>\1</em>", working)
    working = re.sub(r"(?<![A-Za-z0-9_])_(?!\s)(.+?)(?<!\s)_(?![A-Za-z0-9_])", r"<em>\1</em>", working)

    for idx, token_html in enumerate(code_tokens):
        working = working.replace(f"\x00CODE{idx}\x00", token_html)
    return working


def _gfm_lines_to_html(lines: list[str]) -> str:
    """Convert block-level GFM Markdown lines into HTML prior to sanitize_chapter_html."""
    out: list[str] = []
    para_buf: list[str] = []
    idx = 0
    total = len(lines)

    def _flush_para() -> None:
        if para_buf:
            joined = " ".join(part.strip() for part in para_buf if part.strip())
            if joined:
                out.append(f"<p>{_render_md_inline(joined)}</p>")
            para_buf.clear()

    while idx < total:
        line = lines[idx]
        stripped = line.strip()

        if not stripped:
            _flush_para()
            idx += 1
            continue

        fence_m = _MD_FENCE_RE.match(line)
        if fence_m:
            _flush_para()
            marker = fence_m.group(1)
            fence_char = marker[0]
            fence_len = len(marker)
            code_lines: list[str] = []
            idx += 1
            while idx < total:
                close_m = _MD_FENCE_RE.match(lines[idx])
                if (
                    close_m
                    and close_m.group(1)[0] == fence_char
                    and len(close_m.group(1)) >= fence_len
                    and not close_m.group(2).strip()
                ):
                    idx += 1
                    break
                code_lines.append(lines[idx])
                idx += 1
            escaped_code = html.escape("\n".join(code_lines), quote=False)
            out.append(f"<pre><code>{escaped_code}</code></pre>")
            continue

        atx_m = _MD_ATX_HEADING_RE.match(line)
        if atx_m:
            _flush_para()
            lvl = min(6, len(atx_m.group(1)))
            out.append(f"<h{lvl}>{_render_md_inline(atx_m.group(2).strip())}</h{lvl}>")
            idx += 1
            continue

        if _MD_HR_RE.match(line):
            _flush_para()
            out.append("<hr />")
            idx += 1
            continue

        if stripped.startswith(">"):
            _flush_para()
            quote_lines: list[str] = []
            while idx < total and lines[idx].strip().startswith(">"):
                q_line = re.sub(r"^\s*>\s?", "", lines[idx])
                quote_lines.append(q_line)
                idx += 1
            out.append(f"<blockquote>{_gfm_lines_to_html(quote_lines)}</blockquote>")
            continue

        # GFM table
        if "|" in line and idx + 1 < total and _MD_TABLE_SEP_RE.match(lines[idx + 1]):
            _flush_para()
            headers = [c.strip() for c in line.strip().strip("|").split("|")]
            th_html = "".join(f"<th>{_render_md_inline(h)}</th>" for h in headers)
            idx += 2
            body_rows: list[str] = []
            while idx < total and "|" in lines[idx] and lines[idx].strip():
                cells = [c.strip() for c in lines[idx].strip().strip("|").split("|")]
                td_html = "".join(f"<td>{_render_md_inline(c)}</td>" for c in cells)
                body_rows.append(f"<tr>{td_html}</tr>")
                idx += 1
            tbody = f"<tbody>{''.join(body_rows)}</tbody>" if body_rows else ""
            out.append(f"<table><thead><tr>{th_html}</tr></thead>{tbody}</table>")
            continue

        ul_m = _MD_UL_RE.match(line)
        if ul_m:
            _flush_para()
            items: list[str] = []
            while idx < total:
                m_item = _MD_UL_RE.match(lines[idx])
                if not m_item:
                    break
                items.append(f"<li>{_render_md_inline(m_item.group(1).strip())}</li>")
                idx += 1
            out.append(f"<ul>{''.join(items)}</ul>")
            continue

        ol_m = _MD_OL_RE.match(line)
        if ol_m:
            _flush_para()
            items = []
            while idx < total:
                m_item = _MD_OL_RE.match(lines[idx])
                if not m_item:
                    break
                items.append(f"<li>{_render_md_inline(m_item.group(1).strip())}</li>")
                idx += 1
            out.append(f"<ol>{''.join(items)}</ol>")
            continue

        # Raw HTML block tags inside Markdown are passed through so sanitize_chapter_html strips XSS
        if stripped.startswith("<") and stripped.endswith(">"):
            _flush_para()
            out.append(line)
            idx += 1
            continue

        para_buf.append(line)
        idx += 1

    _flush_para()
    return "\n".join(out)


def _parse_markdown(file_path: Path, *, cancel: Callable[[], bool] | None = None) -> BookDocument:
    path_str = str(file_path)
    _check_cancel(cancel, format_name="md", path=path_str)
    with file_path.open("rb") as stream:
        size = os.fstat(stream.fileno()).st_size
        if size <= 0 or size > MAX_TXT_FILE_BYTES:
            _fail("Markdown 文件为空或超过 128 MB 预算", code="md_oversize_or_empty", format_name="md", path=path_str)
        raw = stream.read()

    text = decode_text_bytes(raw)
    allowed_ctrl = {9, 10, 12, 13, 26}
    if any(ord(ch) < 32 and ord(ch) not in allowed_ctrl for ch in text[:_READ_CHUNK]):
        _fail("Markdown 文件包含非法二进制控制字符", code="md_binary_content", format_name="md", path=path_str)

    fm, body_md = _extract_yaml_frontmatter(text)
    fm_title = str(fm.get("title") or "").strip()
    raw_authors = fm.get("authors") or fm.get("author") or ()
    if isinstance(raw_authors, str):
        authors = tuple(a.strip() for a in re.split(r"[,，、;；]", raw_authors) if a.strip())
    elif isinstance(raw_authors, list):
        authors = tuple(str(a).strip() for a in raw_authors if str(a).strip())
    else:
        authors = ()

    # Split body on top-level # and ## headings outside fenced code blocks
    sections: list[tuple[str | None, int, list[str]]] = []
    cur_title: str | None = None
    cur_level = 1
    cur_lines: list[str] = []
    in_fence = False
    fence_char = ""
    fence_len = 0

    for line in body_md.split("\n"):
        fence_m = _MD_FENCE_RE.match(line)
        if fence_m:
            marker = fence_m.group(1)
            if not in_fence:
                in_fence = True
                fence_char = marker[0]
                fence_len = len(marker)
            elif marker[0] == fence_char and len(marker) >= fence_len and not fence_m.group(2).strip():
                in_fence = False
            cur_lines.append(line)
            continue

        if not in_fence:
            atx_m = _MD_ATX_HEADING_RE.match(line)
            if atx_m and len(atx_m.group(1)) in (1, 2):
                if cur_title is not None or any(s.strip() for s in cur_lines):
                    sections.append((cur_title, cur_level, cur_lines))
                cur_title = atx_m.group(2).strip()
                cur_level = len(atx_m.group(1))
                cur_lines = []
                continue

        cur_lines.append(line)

    if cur_title is not None or any(s.strip() for s in cur_lines):
        sections.append((cur_title, cur_level, cur_lines))

    # Load optional sibling relative images referenced by Markdown within 64 MB budget
    base_dir = file_path.parent
    resources: dict[str, MediaResource] = {}
    image_bytes_used = 0

    def _resolve_local_file_img(raw_src: str) -> str | None:
        nonlocal image_bytes_used
        norm_rel = _normalize_local_image_src(raw_src)
        if not norm_rel:
            return None
        if norm_rel in resources:
            return norm_rel
        candidate = (base_dir / Path(*norm_rel.split("/"))).resolve()
        try:
            base_resolved = base_dir.resolve()
            candidate.relative_to(base_resolved)
        except ValueError:
            return norm_rel
        if candidate.is_file() and not candidate.is_symlink():
            try:
                fsize = candidate.stat().st_size
                if 0 < fsize <= MAX_COVER_BYTES and image_bytes_used + fsize <= MAX_IMAGE_RESOURCE_BUDGET:
                    img_bytes = candidate.read_bytes()
                    if _is_valid_image_bytes(img_bytes):
                        resources[norm_rel] = MediaResource(
                            media_id=f"md_img_{len(resources) + 1:04d}",
                            href=norm_rel,
                            mime_type=_guess_image_mime(norm_rel, img_bytes),
                            data=img_bytes,
                        )
                        image_bytes_used += len(img_bytes)
            except OSError:
                pass
        return norm_rel

    inferred_title = fm_title
    if not inferred_title:
        for s_title, s_lvl, _s_lines in sections:
            if s_title and s_lvl == 1:
                inferred_title = s_title
                break
    if not inferred_title:
        inferred_title = file_path.stem or "未命名文档"

    chapters: list[ChapterNode] = []
    for sec_title, sec_lvl, sec_lines in sections:
        _check_cancel(cancel)
        # Skip empty top-level book-title H1 wrapper if followed by real chapters
        if (
            sec_title
            and sec_lvl == 1
            and sec_title == inferred_title
            and not any(line.strip() for line in sec_lines)
            and len(sections) > 1
        ):
            continue
        raw_html = _gfm_lines_to_html(sec_lines)
        clean_html, plain_text = sanitize_chapter_html(raw_html, image_resolver=_resolve_local_file_img)
        ch_title = sec_title or ("前言" if len(sections) > 1 else inferred_title)
        chapters.append(
            ChapterNode(
                index=len(chapters),
                title=ch_title,
                content_text=plain_text,
                content_html=clean_html,
                level=sec_lvl,
                blocks=_blocks_from_plain_text(plain_text),
            )
        )

    if not chapters:
        chapters.append(
            ChapterNode(index=0, title=inferred_title, content_text="", content_html="", level=1)
        )

    raw_cat = str(fm.get("category") or fm.get("genre") or "").strip()
    raw_year = str(fm.get("year") or fm.get("pub_year") or fm.get("date") or "").strip()
    m_yr = _YEAR_RE.search(raw_year)

    meta = BookMetadata(
        title=inferred_title,
        subtitle=str(fm.get("subtitle") or "").strip(),
        authors=authors,
        isbn=_extract_isbn([str(fm.get("isbn") or "")]) or str(fm.get("isbn") or "").strip(),
        language=str(fm.get("language") or fm.get("lang") or "zh").strip() or "zh",
        publisher=str(fm.get("publisher") or "").strip(),
        pub_year=m_yr.group(1) if m_yr else raw_year[:10],
        category=normalize_category_key(raw_cat) if raw_cat else "",
        description=str(fm.get("description") or fm.get("summary") or "").strip(),
        source_url=str(file_path),
        format_hint="md",
    )
    return BookDocument(metadata=meta, chapters=chapters, resources=resources)


# ---------------------------------------------------------------------------
# Standalone HTML (.html / .htm) Parser
# ---------------------------------------------------------------------------

_HTML_H12_SPLIT_RE = re.compile(r"(<h([12])\b[^>]*>.*?</h\2\s*>)", re.IGNORECASE | re.DOTALL)


def _parse_html(file_path: Path, *, cancel: Callable[[], bool] | None = None) -> BookDocument:
    path_str = str(file_path)
    _check_cancel(cancel, format_name="html", path=path_str)
    with file_path.open("rb") as stream:
        size = os.fstat(stream.fileno()).st_size
        if size <= 0 or size > MAX_TXT_FILE_BYTES:
            _fail("HTML 文件为空或超过 128 MB 安全预算", code="html_oversize_or_empty", format_name="html", path=path_str)
        raw = stream.read()

    _verify_xhtml_no_xxe(raw, format_name="html", path=path_str)
    decoded = _decode_xml_or_html_bytes(raw)

    probe = _HtmlHeadAndHeadingExtractor()
    probe.feed(decoded)
    probe.close()

    clean_full_html, full_plain = sanitize_chapter_html(decoded)
    book_title = probe.head_title or probe.first_heading or file_path.stem or "未命名网页图书"
    authors = (
        tuple(a.strip() for a in re.split(r"[,，、;；]", probe.meta_author) if a.strip())
        if probe.meta_author
        else ()
    )

    parts = _HTML_H12_SPLIT_RE.split(clean_full_html)
    chapters: list[ChapterNode] = []

    if len(parts) <= 1:
        chapters.append(
            ChapterNode(
                index=0,
                title=book_title,
                content_text=full_plain,
                content_html=clean_full_html,
                level=1,
                blocks=_blocks_from_plain_text(full_plain),
            )
        )
    else:
        preamble_html = parts[0].strip()
        if preamble_html:
            c_html, p_txt = sanitize_chapter_html(preamble_html)
            if p_txt.strip() or "<img " in c_html:
                chapters.append(
                    ChapterNode(
                        index=0,
                        title="前言",
                        content_text=p_txt,
                        content_html=c_html,
                        level=1,
                        blocks=_blocks_from_plain_text(p_txt),
                    )
                )

        pos = 1
        while pos + 1 < len(parts):
            _check_cancel(cancel)
            heading_markup = parts[pos]
            heading_lvl = int(parts[pos + 1])
            body_markup = parts[pos + 2] if (pos + 2 < len(parts)) else ""
            _, heading_plain = sanitize_chapter_html(heading_markup)
            ch_title = " ".join(heading_plain.split()).strip() or f"第 {len(chapters) + 1} 章"
            c_body, p_body = sanitize_chapter_html(body_markup)

            # Skip empty H1 book-title banner if followed by H2 chapters
            if (
                heading_lvl == 1
                and ch_title == book_title
                and not p_body.strip()
                and "<img " not in c_body
                and pos + 3 < len(parts)
            ):
                pos += 3
                continue

            combined_html = f"{heading_markup}\n{c_body}".strip() if c_body else heading_markup
            chapters.append(
                ChapterNode(
                    index=len(chapters),
                    title=ch_title,
                    content_text=p_body,
                    content_html=combined_html,
                    level=heading_lvl,
                    blocks=_blocks_from_plain_text(p_body),
                )
            )
            pos += 3

        if not chapters:
            chapters.append(
                ChapterNode(
                    index=0,
                    title=book_title,
                    content_text=full_plain,
                    content_html=clean_full_html,
                    level=1,
                    blocks=_blocks_from_plain_text(full_plain),
                )
            )

    meta = BookMetadata(
        title=book_title,
        authors=authors,
        language=probe.lang or "zh",
        description=probe.meta_description,
        source_url=str(file_path),
        format_hint="html",
    )
    return BookDocument(metadata=meta, chapters=chapters)


# ---------------------------------------------------------------------------
# MOBI / AZW3 Lazy Delegation
# ---------------------------------------------------------------------------


def _validate_palmdb_mobi_structure(
    file_path: Path,
    ext: str,
    *,
    cancel: Callable[[], bool] | None = None,
) -> None:
    """Validate PalmDB/MOBI/AZW3 container & Record 0 headers before delegating to ``ebook_mobi``."""
    fmt = ext.lstrip(".").lower() or "mobi"
    path_str = str(file_path)
    _check_cancel(cancel, format_name=fmt, path=path_str)

    with file_path.open("rb") as stream:
        file_size = os.fstat(stream.fileno()).st_size
        if file_size > MAX_FILE_BYTES:
            _fail(
                "MOBI/AZW3 文件超过 512 MB 安全上限",
                code="palmdb_oversize",
                format_name=fmt,
                path=path_str,
            )
        if file_size < 78:
            _fail(
                "PalmDB 文件头被截断（不足 78 字节）",
                code="palmdb_truncated_header",
                format_name=fmt,
                path=path_str,
            )

        pdb_head = stream.read(78)
        if len(pdb_head) < 78:
            _fail(
                "PalmDB 文件头被截断（不足 78 字节）",
                code="palmdb_truncated_header",
                format_name=fmt,
                path=path_str,
            )
        if pdb_head[60:68] not in (b"BOOKMOBI", b"TEXtREAd"):
            _fail(
                "不是可识别的 PalmDB/MOBI/AZW3 文件头",
                code="palmdb_invalid_magic",
                format_name=fmt,
                path=path_str,
            )

        num_records = struct.unpack_from(">H", pdb_head, 76)[0]
        if num_records < 2:
            _fail(
                "PalmDB 记录数无效（少于 2 条记录）",
                code="palmdb_invalid_record_count",
                format_name=fmt,
                path=path_str,
            )

        table_bytes = num_records * 8
        table_end = 78 + table_bytes
        if table_end > file_size:
            _fail(
                "PalmDB 记录表被截断",
                code="palmdb_truncated_record_table",
                format_name=fmt,
                path=path_str,
            )

        _check_cancel(cancel, format_name=fmt, path=path_str)
        raw_table = stream.read(table_bytes)
        if len(raw_table) < table_bytes:
            _fail(
                "PalmDB 记录表读取不完整",
                code="palmdb_truncated_record_table",
                format_name=fmt,
                path=path_str,
            )

        offsets: list[int] = []
        prev_off = table_end
        for idx in range(num_records):
            rec_offset = struct.unpack_from(">I", raw_table, idx * 8)[0]
            if rec_offset < table_end or rec_offset > file_size:
                _fail(
                    "PalmDB 记录偏移越界",
                    code="palmdb_corrupt_record_offsets",
                    format_name=fmt,
                    path=path_str,
                )
            if idx > 0 and rec_offset < prev_off:
                _fail(
                    "PalmDB 记录偏移顺序损坏",
                    code="palmdb_corrupt_record_offsets",
                    format_name=fmt,
                    path=path_str,
                )
            offsets.append(rec_offset)
            prev_off = rec_offset

        rec0_start = offsets[0]
        rec0_end = offsets[1]
        rec0_len = rec0_end - rec0_start
        if rec0_len < 16:
            _fail(
                "MOBI Record 0 头部被截断（不足 16 字节）",
                code="mobi_truncated_record0",
                format_name=fmt,
                path=path_str,
            )
        if rec0_len > MAX_OPF_XML_BYTES:
            _fail(
                "MOBI Record 0 头部超过安全预算",
                code="mobi_oversize_record0",
                format_name=fmt,
                path=path_str,
            )

        stream.seek(rec0_start)
        rec0 = stream.read(rec0_len)
        if len(rec0) < rec0_len:
            _fail(
                "MOBI Record 0 数据被截断",
                code="mobi_truncated_record0",
                format_name=fmt,
                path=path_str,
            )

    (
        compression,
        _unused,
        _text_length,
        text_rec_count,
        _record_size,
        encryption_type,
        _unknown,
    ) = struct.unpack_from(">HHIHHHH", rec0, 0)
    if encryption_type != 0:
        _fail(
            "不支持受 DRM 加密保护的 MOBI/AZW3 文件",
            code="mobi_drm_protected",
            format_name=fmt,
            path=path_str,
        )
    if compression == 17480:
        _fail(
            "暂不支持 HUFF/CDIC 旧版字典压缩的 MOBI 文件",
            code="mobi_unsupported_compression",
            format_name=fmt,
            path=path_str,
        )
    if compression not in (1, 2):
        _fail(
            f"不支持的 PalmDOC 压缩类型：{compression}",
            code="mobi_unsupported_compression",
            format_name=fmt,
            path=path_str,
        )
    if text_rec_count < 1 or text_rec_count >= num_records:
        _fail(
            "MOBI 文本记录范围无效或被截断",
            code="mobi_truncated_text_records",
            format_name=fmt,
            path=path_str,
        )

    if len(rec0) >= 20 and rec0[16:20] == b"MOBI":
        if len(rec0) < 24:
            _fail(
                "MOBI 头部长度字段被截断",
                code="mobi_truncated_header",
                format_name=fmt,
                path=path_str,
            )
        mobi_header_len = struct.unpack_from(">I", rec0, 20)[0]
        if mobi_header_len < 20 or 16 + mobi_header_len > len(rec0):
            _fail(
                "MOBI 扩展头部被截断或长度字段无效",
                code="mobi_truncated_header",
                format_name=fmt,
                path=path_str,
            )
        mobi_end = 16 + mobi_header_len
        if mobi_end >= 176:
            drm_offset, drm_count = struct.unpack_from(">II", rec0, 168)
            if drm_offset not in (0xFFFFFFFF, 0) and drm_offset < len(rec0) and drm_count > 0:
                _fail(
                    "不支持受 DRM 加密保护的 MOBI/AZW3 文件",
                    code="mobi_drm_protected",
                    format_name=fmt,
                    path=path_str,
                )
        if mobi_end >= 132:
            exth_flags = struct.unpack_from(">I", rec0, 128)[0]
            if exth_flags & 0x40:
                exth_off = mobi_end
                if exth_off + 12 > len(rec0):
                    _fail(
                        "MOBI EXTH 元数据头被截断",
                        code="mobi_truncated_exth",
                        format_name=fmt,
                        path=path_str,
                    )
                if rec0[exth_off:exth_off + 4] == b"EXTH":
                    exth_len, _exth_count = struct.unpack_from(">II", rec0, exth_off + 4)
                    if exth_len < 12 or exth_off + exth_len > len(rec0):
                        _fail(
                            "MOBI EXTH 元数据长度越界或被截断",
                            code="mobi_truncated_exth",
                            format_name=fmt,
                            path=path_str,
                        )


def _parse_mobi_or_azw3(
    file_path: Path,
    ext: str,
    *,
    cancel: Callable[[], bool] | None = None,
) -> BookDocument:
    fmt = ext.lstrip(".").lower() or "mobi"
    path_str = str(file_path)
    _validate_palmdb_mobi_structure(file_path, ext, cancel=cancel)
    try:
        _ev.validate_ebook_file(file_path, ext, cancel=cancel)
        from .ebook_mobi import parse_mobi_file

        return parse_mobi_file(file_path, cancel=cancel)
    except EbookParseError:
        raise
    except (ValueError, struct.error, IndexError) as exc:
        if cancel is not None and cancel():
            raise EbookCancelledError("电子书解析已取消", format_name=fmt, path=path_str) from exc
        msg = str(exc) or "MOBI/AZW3 结构损坏"
        raise EbookParseError(
            msg if msg.startswith("电子书") else f"电子书解析校验失败：{msg}",
            code="mobi_parse_error",
            format_name=fmt,
            detail=msg,
            path=path_str,
        ) from exc


# ---------------------------------------------------------------------------
# PDF Parser (PySide6.QtPdf.QPdfDocument primary + Pure-Python stream fallback)
# ---------------------------------------------------------------------------

_PDF_OBJ_RE = re.compile(rb"(\d+)\s+\d+\s+obj\b(.*?)endobj", re.DOTALL)
_PDF_STREAM_RE = re.compile(rb"<<(.*?)>>\s*stream\r?\n(.*?)\r?\n?endstream", re.DOTALL)
_PDF_TOKEN_RE = re.compile(
    rb"(\((?:\\.|[^\\()])*\)|<[0-9A-Fa-f\s]+>|\[(?:\\.|[^\[\]])*\]\s*TJ|T[dDm*]|\'|\"|ET|Tj)"
)
_PDF_ARRAY_ITEM_RE = re.compile(rb"\((?:\\.|[^\\()])*\)|<[0-9A-Fa-f\s]+>")
_PDF_BFCHAR_BLOCK_RE = re.compile(rb"beginbfchar(.*?)endbfchar", re.DOTALL)
_PDF_BFRANGE_BLOCK_RE = re.compile(rb"beginbfrange(.*?)endbfrange", re.DOTALL)
_PDF_HEX_PAIR_RE = re.compile(rb"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>")
_PDF_HEX_RANGE_RE = re.compile(rb"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>")


def _unescape_pdf_literal(inner: bytes) -> bytes:
    out = bytearray()
    i = 0
    n = len(inner)
    while i < n:
        ch = inner[i]
        if ch != 0x5C:  # '\'
            out.append(ch)
            i += 1
            continue
        i += 1
        if i >= n:
            break
        esc = inner[i]
        if esc == ord("n"):
            out.append(0x0A)
            i += 1
        elif esc == ord("r"):
            out.append(0x0D)
            i += 1
        elif esc == ord("t"):
            out.append(0x09)
            i += 1
        elif esc == ord("b"):
            out.append(0x08)
            i += 1
        elif esc == ord("f"):
            out.append(0x0C)
            i += 1
        elif esc in (ord("("), ord(")"), ord("\\")):
            out.append(esc)
            i += 1
        elif esc in (0x0D, 0x0A):
            if esc == 0x0D and i + 1 < n and inner[i + 1] == 0x0A:
                i += 2
            else:
                i += 1
        elif 0x30 <= esc <= 0x37:
            oct_digits = bytes([esc])
            i += 1
            for _ in range(2):
                if i < n and 0x30 <= inner[i] <= 0x37:
                    oct_digits += bytes([inner[i]])
                    i += 1
                else:
                    break
            out.append(int(oct_digits, 8) & 0xFF)
        else:
            out.append(esc)
            i += 1
    return bytes(out)


def _decode_pdf_bytes_token(raw_bytes: bytes, cmap: dict[int, str] | None = None) -> str:
    if not raw_bytes:
        return ""
    if raw_bytes.startswith(b"\xfe\xff"):
        return raw_bytes[2:].decode("utf-16-be", errors="replace")
    if raw_bytes.startswith(b"\xff\xfe"):
        return raw_bytes[2:].decode("utf-16-le", errors="replace")
    if cmap:
        if len(raw_bytes) % 2 == 0 and all(
            (int.from_bytes(raw_bytes[i:i + 2], "big") in cmap)
            for i in range(0, len(raw_bytes), 2)
        ):
            return "".join(
                cmap[int.from_bytes(raw_bytes[i:i + 2], "big")]
                for i in range(0, len(raw_bytes), 2)
            )
        if all(b in cmap for b in raw_bytes):
            return "".join(cmap[b] for b in raw_bytes)
    try:
        return raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return raw_bytes.decode("latin-1", errors="replace")


def _parse_tounicode_cmap(stream_data: bytes) -> dict[int, str]:
    cmap: dict[int, str] = {}
    for block in _PDF_BFCHAR_BLOCK_RE.findall(stream_data):
        for src_hex, dst_hex in _PDF_HEX_PAIR_RE.findall(block):
            code = int(src_hex, 16)
            dst_str = dst_hex.decode("ascii")
            dst_raw = bytes.fromhex(dst_str if len(dst_str) % 2 == 0 else ("0" + dst_str))
            cmap[code] = dst_raw.decode("utf-16-be", errors="replace")
    for block in _PDF_BFRANGE_BLOCK_RE.findall(stream_data):
        for start_h, end_h, dst_h in _PDF_HEX_RANGE_RE.findall(block):
            start_code = int(start_h, 16)
            end_code = int(end_h, 16)
            if end_code - start_code > 4096:
                continue
            base_val = int(dst_h, 16)
            byte_len = max(2, (len(dst_h) + 1) // 2)
            for offset in range(end_code - start_code + 1):
                target_bytes = (base_val + offset).to_bytes(byte_len, "big")
                cmap[start_code + offset] = target_bytes.decode("utf-16-be", errors="replace")
    return cmap


def _extract_pdf_stream_text(content: bytes, cmap: dict[int, str]) -> str:
    lines: list[str] = []
    cur: list[str] = []
    last_str = ""

    for match in _PDF_TOKEN_RE.finditer(content):
        tok = match.group(0)
        if tok.startswith(b"(") and tok.endswith(b")"):
            last_str = _decode_pdf_bytes_token(_unescape_pdf_literal(tok[1:-1]), cmap)
        elif tok.startswith(b"<") and tok.endswith(b">"):
            hex_str = re.sub(rb"\s+", b"", tok[1:-1]).decode("ascii", errors="ignore")
            if len(hex_str) % 2 == 1:
                hex_str += "0"
            try:
                last_str = _decode_pdf_bytes_token(bytes.fromhex(hex_str), cmap)
            except ValueError:
                last_str = ""
        elif tok == b"Tj":
            if last_str:
                cur.append(last_str)
                last_str = ""
        elif tok in (b"'", b'"'):
            if cur:
                lines.append("".join(cur).strip())
                cur.clear()
            if last_str:
                cur.append(last_str)
                last_str = ""
        elif tok.endswith(b"TJ"):
            arr_body = tok[:-2].strip()
            parts: list[str] = []
            for item_m in _PDF_ARRAY_ITEM_RE.finditer(arr_body):
                sub = item_m.group(0)
                if sub.startswith(b"("):
                    parts.append(_decode_pdf_bytes_token(_unescape_pdf_literal(sub[1:-1]), cmap))
                elif sub.startswith(b"<"):
                    hx = re.sub(rb"\s+", b"", sub[1:-1]).decode("ascii", errors="ignore")
                    if len(hx) % 2 == 1:
                        hx += "0"
                    try:
                        parts.append(_decode_pdf_bytes_token(bytes.fromhex(hx), cmap))
                    except ValueError:
                        pass
            if parts:
                cur.append("".join(parts))
        elif tok in (b"Td", b"TD", b"T*", b"ET"):
            if cur:
                joined = "".join(cur).strip()
                if joined:
                    lines.append(joined)
                cur.clear()

    if cur:
        joined = "".join(cur).strip()
        if joined:
            lines.append(joined)
    return "\n".join(line for line in lines if line)


def _decompress_pdf_stream(dict_bytes: bytes, raw_stream: bytes, *, max_out: int = 16 * 1024 * 1024) -> bytes:
    if b"/FlateDecode" not in dict_bytes:
        return raw_stream[:max_out]
    decomp = zlib.decompressobj()
    try:
        out = decomp.decompress(raw_stream, max_out)
        return out
    except zlib.error:
        return b""


def _parse_pdf_pure_python_fallback(
    file_path: Path,
    *,
    cancel: Callable[[], bool] | None = None,
) -> tuple[str, tuple[str, ...], str, list[str]]:
    """Lightweight pure-Python PDF metadata and per-page text stream fallback."""
    _check_cancel(cancel)
    max_fallback_read = min(64 * 1024 * 1024, MAX_PDF_FILE_BYTES)
    with file_path.open("rb") as handle:
        raw = handle.read(max_fallback_read)

    objects: dict[int, bytes] = {}
    streams: dict[int, bytes] = {}
    cmap: dict[int, str] = {}

    for match in _PDF_OBJ_RE.finditer(raw):
        _check_cancel(cancel)
        obj_num = int(match.group(1))
        obj_body = match.group(2)
        objects[obj_num] = obj_body
        st_m = _PDF_STREAM_RE.search(obj_body)
        if st_m:
            decoded_st = _decompress_pdf_stream(st_m.group(1), st_m.group(2))
            streams[obj_num] = decoded_st
            if b"beginbfchar" in decoded_st or b"beginbfrange" in decoded_st:
                cmap.update(_parse_tounicode_cmap(decoded_st))

    info_obj_nums: list[int] = [
        int(m.group(1)) for m in re.finditer(rb"/Info\s+(\d+)\s+\d+\s+R\b", raw)
    ]
    candidate_info_bodies: list[bytes] = [
        objects[num] for num in reversed(info_obj_nums) if num in objects
    ]
    for obj_num, body in objects.items():
        if obj_num not in info_obj_nums and not re.search(rb"/(?:Dest|Parent|Type|First|Next|Prev)\b", body):
            candidate_info_bodies.append(body)

    def _extract_info_field(field_name: bytes) -> str:
        pat_lit = re.compile(rb"/" + field_name + rb"\s*\(((?:\\.|[^\\()])*)\)")
        pat_hex = re.compile(rb"/" + field_name + rb"\s*<([0-9A-Fa-f\s]+)>")
        for body in candidate_info_bodies:
            m_l = pat_lit.search(body)
            if m_l:
                val = _decode_pdf_bytes_token(_unescape_pdf_literal(m_l.group(1))).strip()
                if val:
                    return val
            m_h = pat_hex.search(body)
            if m_h:
                hx = re.sub(rb"\s+", b"", m_h.group(1)).decode("ascii", errors="ignore")
                if len(hx) % 2 == 0 and hx:
                    val = _decode_pdf_bytes_token(bytes.fromhex(hx)).strip()
                    if val:
                        return val
        return ""

    title = _extract_info_field(b"Title")
    author_raw = _extract_info_field(b"Author")
    subject = _extract_info_field(b"Subject")
    authors = (
        tuple(a.strip() for a in re.split(r"[,，、;；]", author_raw) if a.strip())
        if author_raw
        else ()
    )

    page_texts: list[str] = []
    for obj_num in sorted(objects):
        body = objects[obj_num]
        if not re.search(rb"/Type\s*/Page\b", body):
            continue
        _check_cancel(cancel)
        content_refs: list[int] = []
        m_arr = re.search(rb"/Contents\s*\[(.*?)\]", body, re.DOTALL)
        if m_arr:
            content_refs = [int(m.group(1)) for m in re.finditer(rb"(\d+)\s+\d+\s+R\b", m_arr.group(1))]
        else:
            m_single = re.search(rb"/Contents\s+(\d+)\s+\d+\s+R\b", body)
            if m_single:
                content_refs = [int(m_single.group(1))]
        chunks = [
            _extract_pdf_stream_text(streams[ref], cmap)
            for ref in content_refs
            if ref in streams
        ]
        page_texts.append("\n".join(c for c in chunks if c).strip())

    if not page_texts and streams:
        for obj_num in sorted(streams):
            txt = _extract_pdf_stream_text(streams[obj_num], cmap).strip()
            if txt:
                page_texts.append(txt)

    return title, authors, subject, page_texts


def _normalize_pdf_page_text(raw_page_text: str) -> str:
    if not raw_page_text:
        return ""
    text = raw_page_text.replace("\r\n", "\n").replace("\r", "\n")
    lines = [line.strip() for line in text.split("\n")]
    return "\n".join(line for line in lines if line)


def _build_pdf_chapters(
    book_title: str,
    page_texts: list[str],
    bookmarks: list[tuple[str, int, int]],
) -> list[ChapterNode]:
    """Group PDF page texts into ChapterNodes using PDF bookmarks, headings, or page groups."""
    total_pages = len(page_texts)
    if total_pages == 0:
        return [ChapterNode(index=0, title=book_title, content_text="", content_html="", level=1)]

    # Strategy 1: Use explicit PDF outline bookmarks if available
    valid_bms = [
        (title.strip(), max(1, min(6, lvl)), page_idx)
        for title, lvl, page_idx in bookmarks
        if title.strip() and 0 <= page_idx < total_pages
    ]
    if valid_bms:
        valid_bms.sort(key=lambda item: item[2])
        chapters: list[ChapterNode] = []
        if valid_bms[0][2] > 0:
            pre_pages = [p for p in page_texts[: valid_bms[0][2]] if p]
            if pre_pages:
                pre_txt = "\n\n".join(pre_pages)
                paras = [line for line in pre_txt.splitlines() if line.strip()]
                h_body, blks = _paragraphs_to_html_and_blocks("前言", paras)
                chapters.append(
                    ChapterNode(
                        index=0,
                        title="前言",
                        content_text="\n\n".join(paras),
                        content_html=h_body,
                        level=1,
                        blocks=blks,
                    )
                )

        for idx, (bm_title, bm_lvl, start_page) in enumerate(valid_bms):
            next_page = valid_bms[idx + 1][2] if idx + 1 < len(valid_bms) else total_pages
            end_page = max(start_page + 1, next_page) if next_page > start_page else start_page + 1
            slice_pages = [p for p in page_texts[start_page:min(total_pages, end_page)] if p]
            joined = "\n\n".join(slice_pages)
            paras = [line for line in joined.splitlines() if line.strip()]
            h_body, blks = _paragraphs_to_html_and_blocks(bm_title, paras)
            chapters.append(
                ChapterNode(
                    index=len(chapters),
                    title=bm_title,
                    content_text="\n\n".join(paras),
                    content_html=h_body,
                    level=bm_lvl,
                    href=f"page={start_page + 1}",
                    blocks=blks,
                )
            )
        if chapters:
            return chapters

    # Strategy 2: Check if combined text has clear CN/EN chapter headings
    non_empty_pages = [(idx, txt) for idx, txt in enumerate(page_texts) if txt]
    combined = "\n\n".join(txt for _, txt in non_empty_pages)
    if combined:
        heading_hits = sum(
            1 for line in combined.splitlines() if _match_txt_heading(line) is not None
        )
        if heading_hits >= 2:
            return split_txt_chapters(combined, fallback_title=book_title)

    # Strategy 3: Per-page (for <= 60 pages) or 10-page section chapters (for large PDFs)
    chapters = []
    step = 1 if total_pages <= 60 else 10
    for start in range(0, total_pages, step):
        end = min(total_pages, start + step)
        seg_texts = [p for p in page_texts[start:end] if p]
        if not seg_texts and total_pages > 1:
            continue
        ch_title = (
            f"第 {start + 1} 页"
            if step == 1
            else (f"第 {start + 1} 页" if start + 1 == end else f"第 {start + 1}–{end} 页")
        )
        joined = "\n\n".join(seg_texts)
        paras = [line for line in joined.splitlines() if line.strip()]
        h_body, blks = _paragraphs_to_html_and_blocks(ch_title, paras)
        chapters.append(
            ChapterNode(
                index=len(chapters),
                title=ch_title,
                content_text="\n\n".join(paras),
                content_html=h_body,
                level=1,
                href=f"page={start + 1}",
                blocks=blks,
            )
        )

    if not chapters:
        chapters.append(ChapterNode(index=0, title=book_title, content_text="", content_html="", level=1))
    return chapters


def _parse_pdf(file_path: Path, *, cancel: Callable[[], bool] | None = None) -> BookDocument:
    """Extract PDF metadata, outline bookmarks, and per-page text via QtPdf or pure-Python fallback."""
    path_str = str(file_path)
    try:
        _ev.validate_ebook_file(file_path, "pdf", cancel=cancel)
    except ValueError as exc:
        if cancel is not None and cancel():
            raise EbookCancelledError("电子书解析已取消", format_name="pdf", path=path_str) from exc
        msg = str(exc) or "PDF 结构无效"
        raise EbookParseError(msg, code="pdf_corrupt", format_name="pdf", detail=msg, path=path_str) from exc
    _check_cancel(cancel, format_name="pdf", path=path_str)

    qt_succeeded = False
    title = ""
    authors: tuple[str, ...] = ()
    subject = ""
    pub_year = ""
    page_texts: list[str] = []
    bookmarks: list[tuple[str, int, int]] = []

    try:
        from PySide6.QtCore import QFile, QIODevice, QModelIndex
        from PySide6.QtPdf import QPdfBookmarkModel, QPdfDocument

        qfile = QFile(str(file_path))
        if qfile.open(QIODevice.OpenModeFlag.ReadOnly):
            pdf_doc = QPdfDocument()
            try:
                pdf_doc.load(qfile)
                if (
                    pdf_doc.status() == QPdfDocument.Status.Ready
                    and pdf_doc.error() == QPdfDocument.Error.None_
                    and pdf_doc.pageCount() > 0
                ):
                    raw_title = str(pdf_doc.metaData(QPdfDocument.MetaDataField.Title) or "").strip()
                    raw_author = str(pdf_doc.metaData(QPdfDocument.MetaDataField.Author) or "").strip()
                    raw_subject = str(pdf_doc.metaData(QPdfDocument.MetaDataField.Subject) or "").strip()
                    raw_date = str(pdf_doc.metaData(QPdfDocument.MetaDataField.CreationDate) or "").strip()

                    title = raw_title
                    if raw_author:
                        authors = tuple(
                            a.strip() for a in re.split(r"[,，、;；]", raw_author) if a.strip()
                        )
                    subject = raw_subject
                    if raw_date:
                        m_yr = _YEAR_RE.search(raw_date)
                        if m_yr:
                            pub_year = m_yr.group(1)

                    # Extract bookmarks tree via QPdfBookmarkModel
                    bm_model = QPdfBookmarkModel()
                    bm_model.setDocument(pdf_doc)
                    title_role = int(QPdfBookmarkModel.Role.Title)
                    page_role = int(QPdfBookmarkModel.Role.Page)
                    level_role = int(QPdfBookmarkModel.Role.Level)

                    def _walk_bm(parent_idx: QModelIndex, depth: int) -> None:
                        rows = bm_model.rowCount(parent_idx)
                        for row in range(rows):
                            idx = bm_model.index(row, 0, parent_idx)
                            bm_t = str(bm_model.data(idx, title_role) or "").strip()
                            bm_p = bm_model.data(idx, page_role)
                            bm_l = bm_model.data(idx, level_role)
                            if bm_t and isinstance(bm_p, int) and bm_p >= 0:
                                lvl = (int(bm_l) + 1) if isinstance(bm_l, int) else depth
                                bookmarks.append((bm_t, max(1, lvl), bm_p))
                            _walk_bm(idx, depth + 1)

                    _walk_bm(QModelIndex(), 1)
                    bm_model.setDocument(None)

                    page_count = pdf_doc.pageCount()
                    for page_idx in range(page_count):
                        _check_cancel(cancel)
                        selection = pdf_doc.getAllText(page_idx)
                        raw_txt = selection.text() if selection is not None else ""
                        page_texts.append(_normalize_pdf_page_text(raw_txt))
                    qt_succeeded = True
            finally:
                pdf_doc.close()
                qfile.close()
    except ImportError:
        qt_succeeded = False

    if not qt_succeeded or not any(page_texts):
        fb_title, fb_authors, fb_subject, fb_pages = _parse_pdf_pure_python_fallback(
            file_path,
            cancel=cancel,
        )
        if not title and fb_title:
            title = fb_title
        if not authors and fb_authors:
            authors = fb_authors
        if not subject and fb_subject:
            subject = fb_subject
        if not any(page_texts) and any(fb_pages):
            page_texts = [_normalize_pdf_page_text(p) for p in fb_pages]

    final_title = title or file_path.stem or "未命名 PDF"
    chapters = _build_pdf_chapters(final_title, page_texts, bookmarks)
    meta = BookMetadata(
        title=final_title,
        authors=authors,
        language="zh",
        pub_year=pub_year,
        category=normalize_category_key(subject) if subject else "",
        description=subject,
        source_url=str(file_path),
        format_hint="pdf",
    )
    return BookDocument(metadata=meta, chapters=chapters)


# ---------------------------------------------------------------------------
# Unified Format Dispatcher
# ---------------------------------------------------------------------------


def parse_ebook_file(path: Path | str, *, cancel: Callable[[], bool] | None = None) -> BookDocument:
    """Validate structural safety and parse a local ebook file into a BookDocument AST."""
    _check_cancel(cancel)
    file_path = Path(os.fspath(path))
    path_str = str(file_path)
    if file_path.is_symlink():
        _fail("拒绝解析符号链接电子书路径", code="symlink_rejected", path=path_str)
    ext = file_path.suffix.lower()
    if ext not in SUPPORTED_PARSE_EXTENSIONS:
        _fail(
            f"不支持的电子书格式：{ext or '<无扩展名>'}",
            code="unsupported_format",
            format_name=ext.lstrip("."),
            path=path_str,
        )

    if ext == ".epub":
        return _parse_epub(file_path, cancel=cancel)
    if ext == ".txt":
        return _parse_txt(file_path, cancel=cancel)
    if ext == ".fb2":
        return _parse_fb2(file_path, cancel=cancel)
    if ext in (".md", ".markdown"):
        return _parse_markdown(file_path, cancel=cancel)
    if ext in (".html", ".htm"):
        return _parse_html(file_path, cancel=cancel)
    if ext in (".mobi", ".azw3"):
        return _parse_mobi_or_azw3(file_path, ext, cancel=cancel)
    return _parse_pdf(file_path, cancel=cancel)


__all__ = [
    "EbookCancelledError",
    "EbookParseError",
    "MAX_COMPRESSION_RATIO",
    "MAX_ENTRIES",
    "MAX_EXPANDED_BYTES",
    "MAX_IMAGE_RESOURCE_BUDGET",
    "MAX_MEMBER_BYTES",
    "MAX_XML_DEPTH",
    "MAX_XML_NODES",
    "SUPPORTED_PARSE_EXTENSIONS",
    "TXT_LONG_CHAPTER_THRESHOLD",
    "TXT_VIRTUAL_CHUNK_TARGET",
    "decode_text_bytes",
    "parse_ebook_file",
    "reparse_book_chapters",
    "reparse_txt_chapters",
    "sanitize_chapter_html",
    "split_txt_chapters",
]
