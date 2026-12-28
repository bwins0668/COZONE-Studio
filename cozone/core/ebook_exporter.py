"""Universal offline ebook and reading-annotations exporter.

Provides five pure-Python direct format exporters (TXT, EPUB 3.2/2.0, Markdown,
single-file offline HTML5, FictionBook 2.0 XML), a unified 8-format dispatcher
``export_book`` (also delegating PDF, MOBI, and AZW3), and ``export_annotations``
for exporting grouped highlights and reading notes.
"""
from __future__ import annotations

import base64
from collections.abc import Iterable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import errno
import html
from html.parser import HTMLParser
import inspect
import os
from pathlib import Path
import posixpath
import re
import tempfile
import threading
from typing import Callable, Iterator
from urllib.parse import unquote, urlsplit
import uuid
import xml.etree.ElementTree as ET
import zipfile

from . import durable
from .ebook_ast import (
    CATEGORY_LABELS,
    AnnotationItem,
    BlockNode,
    BookDocument,
    BookMetadata,
    ChapterNode,
    ExportOptions,
    InlineSpan,
)
from .ebook_validation import validate_ebook_file

_INVALID_XML_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
_INVALID_TXT_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ud800-\udfff]")
_DOCTYPES_RE = re.compile(br"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_EINK_CHAPTER_RE = re.compile(
    r"^(?:正文\s*)?第\s*[零一二三四五六七八九十百千万〇两0-9]+\s*[章节回卷集部篇]"
)
_GFM_SLUG_STRIP_RE = re.compile(r"[^\w\u4e00-\u9fff\- ]+", re.UNICODE)
_WS_COLLAPSE_RE = re.compile(r"[ \t\f\v]+")

_SUPPORTED_TXT_ENCODINGS: dict[str, str] = {
    "utf-8": "utf-8",
    "utf8": "utf-8",
    "utf-8-sig": "utf-8-sig",
    "utf8-sig": "utf-8-sig",
    "utf-8-bom": "utf-8-sig",
    "gb18030": "gb18030",
    "gbk": "gb18030",
    "gb2312": "gb18030",
}

_COLOR_LABELS: dict[str, str] = {
    "sand": "暖沙",
    "sage": "青灰",
    "lavender": "淡紫",
    "clay": "陶土",
}

_SKIP_HTML_TAGS: frozenset[str] = frozenset({
    "script",
    "style",
    "head",
    "noscript",
    "template",
    "iframe",
    "object",
    "embed",
    "form",
    "svg",
})


@dataclass(slots=True)
class _PackagedImage:
    res_id: str
    epub_href: str
    md_href: str
    fb2_id: str
    mime_type: str
    ext: str
    data: bytes

    def data_uri(self) -> str:
        b64 = base64.b64encode(self.data).decode("ascii")
        return f"data:{self.mime_type};base64,{b64}"


@dataclass(slots=True)
class _RenderBlock:
    kind: str = "p"
    text: str = ""
    spans: tuple[InlineSpan, ...] = ()
    image_href: str = ""
    alt: str = ""


def _check_cancel(cancel) -> None:
    if cancel is None:
        return
    if callable(cancel):
        if cancel():
            raise ValueError("电子书导出已取消")
        return
    is_set = getattr(cancel, "is_set", None)
    if callable(is_set) and is_set():
        raise ValueError("电子书导出已取消")


def _notify_progress(progress_cb: Callable | None, done: int, total: int, label: str = "") -> None:
    if progress_cb is None:
        return
    safe_total = max(1, total)
    safe_done = max(0, min(done, safe_total))
    try:
        sig = inspect.signature(progress_cb)
        params = list(sig.parameters.values())
        has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
        positional = [
            p for p in params
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        if has_varargs or len(positional) >= 3:
            progress_cb(safe_done, safe_total, label)
        elif len(positional) == 2:
            progress_cb(safe_done, safe_total)
        elif len(positional) == 1:
            progress_cb(safe_done / safe_total)
        else:
            progress_cb()
    except (TypeError, ValueError):
        try:
            progress_cb(safe_done, safe_total)
        except TypeError:
            progress_cb(safe_done / safe_total)


_PUBLISH_LOCK = threading.Lock()


@dataclass(slots=True)
class _OwnedTempHandle:
    path: Path
    target: Path
    ident: tuple[int, int] | None
    committed: bool = False

    def refresh_identity(self) -> None:
        self.ident = _file_identity(self.path, follow_symlinks=False)


@dataclass(slots=True)
class _ProtectedPathRef:
    raw: Path
    canonical_key: tuple[str, str]
    ident: tuple[int, int] | None


def _file_identity(path: Path | str, *, follow_symlinks: bool = True) -> tuple[int, int] | None:
    try:
        st = os.stat(path, follow_symlinks=follow_symlinks)
    except OSError:
        return None
    if not st.st_ino:
        return None
    return (st.st_dev, st.st_ino)


def _canonical_parent_and_name(path: Path | str) -> tuple[str, str]:
    p = Path(os.fspath(path))
    try:
        real_parent = os.path.realpath(os.fspath(p.parent))
    except OSError:
        real_parent = os.path.abspath(os.fspath(p.parent))
    return (os.path.normcase(os.path.normpath(real_parent)), p.name.casefold())


def _collect_protected_refs(paths: Iterable[Path | str] | None) -> list[_ProtectedPathRef]:
    if not paths:
        return []
    refs: list[_ProtectedPathRef] = []
    seen: set[tuple[str, str]] = set()
    for item in paths:
        if not item:
            continue
        p = Path(os.fspath(item))
        key = _canonical_parent_and_name(p)
        ident = _file_identity(p, follow_symlinks=True)
        dedup_key = (f"{ident[0]}:{ident[1]}" if ident is not None else "", f"{key[0]}/{key[1]}")
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        refs.append(_ProtectedPathRef(raw=p, canonical_key=key, ident=ident))
    return refs


def _dir_has_casefold_entry(directory: Path, target_name: str) -> bool:
    folded = target_name.casefold()
    try:
        with os.scandir(directory) as it:
            for entry in it:
                if entry.name.casefold() == folded:
                    return True
    except OSError:
        return False
    return False


def _candidate_conflicts(
    candidate: Path,
    protected_refs: list[_ProtectedPathRef],
    reserved_keys: set[tuple[str, str]] | None = None,
) -> bool:
    cand_key = _canonical_parent_and_name(candidate)
    if reserved_keys and cand_key in reserved_keys:
        return True
    if os.path.lexists(candidate):
        return True
    if _dir_has_casefold_entry(candidate.parent, candidate.name):
        return True
    cand_ident = _file_identity(candidate, follow_symlinks=True)
    for ref in protected_refs:
        if cand_key == ref.canonical_key:
            return True
        if cand_ident is not None and ref.ident is not None and cand_ident == ref.ident:
            return True
        try:
            if os.path.exists(candidate) and os.path.exists(ref.raw) and os.path.samefile(candidate, ref.raw):
                return True
        except OSError:
            pass
    return False


def _iter_candidate_paths(target: Path) -> Iterator[Path]:
    yield target
    stem = target.stem
    suffix = target.suffix
    counter = 2
    while True:
        yield target.with_name(f"{stem} ({counter}){suffix}")
        counter += 1


def plan_nonconflicting_output_path(
    out_path: Path | str,
    *,
    protected_paths: Iterable[Path | str] | None = None,
    reserved_paths: Iterable[Path | str] | None = None,
) -> Path:
    """Preview the final non-overwriting output path without touching the filesystem."""
    target = Path(os.fspath(out_path))
    protected_refs = _collect_protected_refs(protected_paths)
    reserved_keys = {_canonical_parent_and_name(p) for p in (reserved_paths or ()) if p}
    for candidate in _iter_candidate_paths(target):
        if not _candidate_conflicts(candidate, protected_refs, reserved_keys):
            return candidate
    return target  # pragma: no cover


def _unlink_if_owned(path: Path, expected_ident: tuple[int, int] | None) -> None:
    try:
        st = os.stat(path, follow_symlinks=False)
    except OSError:
        return
    if expected_ident is not None and st.st_ino and (st.st_dev, st.st_ino) != expected_ident:
        return
    try:
        os.unlink(path)
    except OSError:
        pass


def _verify_owned_temp(handle: _OwnedTempHandle) -> None:
    try:
        st = os.stat(handle.path, follow_symlinks=False)
    except OSError as exc:
        raise OSError(errno.ENOENT, "导出临时文件缺失或无法访问", os.fspath(handle.path)) from exc
    if handle.ident is not None and st.st_ino and (st.st_dev, st.st_ino) != handle.ident:
        raise OSError(errno.EEXIST, "导出临时文件在提交前已被外部替换", os.fspath(handle.path))
    if st.st_size <= 0:
        raise ValueError("导出临时文件为空，已中止提交")


@contextmanager
def _owned_sibling_temp(out_path: Path | str) -> Iterator[_OwnedTempHandle]:
    target = Path(os.fspath(out_path))
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, raw_tmp = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    fd_owned = True
    tmp_path = Path(raw_tmp)
    ident: tuple[int, int] | None = None
    try:
        try:
            st = os.fstat(fd)
            ident = (st.st_dev, st.st_ino) if st.st_ino else None
        except OSError:
            ident = None
        os.close(fd)
        fd_owned = False
        handle = _OwnedTempHandle(path=tmp_path, target=target, ident=ident)
    except BaseException:
        if fd_owned:
            try:
                os.close(fd)
            except OSError:
                pass
        _unlink_if_owned(tmp_path, ident)
        raise
    try:
        yield handle
    finally:
        if not handle.committed:
            _unlink_if_owned(handle.path, handle.ident)


@contextmanager
def _sibling_temp_path(out_path: Path | str) -> Iterator[tuple[Path, Path]]:
    with _owned_sibling_temp(out_path) as handle:
        yield handle.path, handle.target


def _publish_owned_temp(
    handle: _OwnedTempHandle,
    *,
    protected_paths: Iterable[Path | str] | None = None,
    cancel=None,
) -> Path:
    _check_cancel(cancel)
    _verify_owned_temp(handle)
    protected_refs = _collect_protected_refs(protected_paths)
    with _PUBLISH_LOCK:
        for candidate in _iter_candidate_paths(handle.target):
            _check_cancel(cancel)
            _verify_owned_temp(handle)
            if _candidate_conflicts(candidate, protected_refs):
                continue
            try:
                os.link(handle.path, candidate)
            except FileExistsError:
                continue
            except OSError as exc:
                if exc.errno in (errno.ENOSPC, errno.EDQUOT, errno.EACCES, errno.EROFS):
                    raise
                try:
                    rfd = os.open(os.fspath(candidate), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666)
                except FileExistsError:
                    continue
                try:
                    os.close(rfd)
                except OSError:
                    pass
                try:
                    _verify_owned_temp(handle)
                    durable._replace(
                        handle.path,
                        candidate,
                        durable.BACKGROUND_RETRIES,
                        durable.BACKGROUND_MAX_WAIT,
                    )
                    handle.committed = True
                    return candidate
                except BaseException:
                    try:
                        os.unlink(candidate)
                    except OSError:
                        pass
                    raise
            else:
                handle.committed = True
                _unlink_if_owned(handle.path, handle.ident)
                return candidate
    raise OSError(errno.EEXIST, "无法分配不冲突的导出目标路径", os.fspath(handle.target))


def _validate_text_temp_file(tmp_path: Path, *, min_bytes: int = 8, cancel=None) -> None:
    _check_cancel(cancel)
    raw = tmp_path.read_bytes()
    if len(raw) < min_bytes:
        raise ValueError("导出文本内容过短，校验未通过")
    raw.decode("utf-8")


def _validate_html_temp_file(tmp_path: Path, *, cancel=None) -> None:
    _check_cancel(cancel)
    raw = tmp_path.read_bytes()
    if len(raw) < 32:
        raise ValueError("HTML 导出文件过短，校验未通过")
    text = raw.decode("utf-8")
    if "<!DOCTYPE html>" not in text or "</html>" not in text:
        raise ValueError("HTML 结构不完整，校验未通过")


def _validate_fb2_temp_file(tmp_path: Path, *, cancel=None) -> None:
    _check_cancel(cancel)
    raw = tmp_path.read_bytes()
    if len(raw) < 32:
        raise ValueError("FB2 导出文件过短，校验未通过")
    _assert_strict_xml(raw, "FictionBook 2.0")


def _validate_markdown_zip_temp_file(tmp_path: Path, *, cancel=None) -> None:
    _check_cancel(cancel)
    if not zipfile.is_zipfile(tmp_path):
        raise ValueError("Markdown ZIP 归档结构无效")
    with zipfile.ZipFile(tmp_path, "r") as zf:
        if "book.md" not in zf.namelist():
            raise ValueError("Markdown ZIP 缺少主文件 book.md")
        if len(zf.read("book.md")) < 8:
            raise ValueError("Markdown ZIP 主文件内容为空")
        bad_member = zf.testzip()
        if bad_member is not None:
            raise ValueError(f"Markdown ZIP 成员损坏：{bad_member}")


def _atomic_write_bytes(
    out_path: Path | str,
    payload: bytes,
    *,
    cancel=None,
    validator: Callable[[Path], None] | None = None,
    protected_paths: Iterable[Path | str] | None = None,
) -> Path:
    _check_cancel(cancel)
    with _owned_sibling_temp(out_path) as handle:
        with open(handle.path, "wb") as fh:
            fh.write(payload)
            fh.flush()
            durable._sync(fh.fileno())
        _check_cancel(cancel)
        if validator is not None:
            validator(handle.path)
        return _publish_owned_temp(handle, protected_paths=protected_paths, cancel=cancel)


def _clean_xml(value: str) -> str:
    if not value:
        return ""
    return _INVALID_XML_CHARS_RE.sub("", value)


def _clean_txt(value: str) -> str:
    if not value:
        return ""
    return _INVALID_TXT_CTRL_RE.sub("", value)


def _xml_esc(value: str) -> str:
    return html.escape(_clean_xml(value), quote=True)


def _assert_strict_xml(raw_xml: bytes, label: str = "XML") -> None:
    if _DOCTYPES_RE.search(raw_xml.replace(b"\0", b"")):
        raise ValueError(f"{label} 不允许包含 DOCTYPE 或实体声明")
    try:
        ET.fromstring(raw_xml)
    except ET.ParseError as exc:
        raise ValueError(f"{label} XML 结构校验失败：{exc}") from exc


def _resolve_txt_encoding(raw_encoding: str) -> str:
    key = (raw_encoding or "utf-8").strip().lower()
    resolved = _SUPPORTED_TXT_ENCODINGS.get(key)
    if resolved is None:
        raise ValueError(f"不支持的 TXT 编码：{raw_encoding!r}")
    return resolved


def _resolve_line_ending(raw_ending: str) -> str:
    return "\r\n" if raw_ending == "\r\n" else "\n"


def _normalize_newlines(text: str, nl: str) -> str:
    unified = text.replace("\r\n", "\n").replace("\r", "\n")
    return unified if nl == "\n" else unified.replace("\n", "\r\n")


def _format_eink_chapter_header(seq_num: int, raw_title: str) -> str:
    title = _clean_txt(raw_title or "").strip()
    if not title:
        return f"第{seq_num}章"
    if _EINK_CHAPTER_RE.match(title):
        return title
    return f"第{seq_num}章 {title}"


def _display_chapter_title(seq_num: int, raw_title: str) -> str:
    title = _clean_xml(raw_title or "").strip()
    return title if title else f"第{seq_num}章"


def _effective_chapters(doc: BookDocument) -> list[ChapterNode]:
    if doc.chapters:
        return list(doc.chapters)
    fallback_title = _clean_txt(doc.metadata.title or "").strip() or "正文"
    fallback_body = _clean_txt(doc.metadata.description or "").strip() or "（暂无正文内容）"
    return [ChapterNode(index=0, title=fallback_title, content_text=fallback_body)]


def _detect_image_mime(data: bytes, hint_mime: str = "", hint_href: str = "") -> tuple[str, str]:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", ".jpg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp", ".webp"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif", ".gif"
    lowered_mime = (hint_mime or "").strip().lower()
    if lowered_mime == "image/png":
        return "image/png", ".png"
    if lowered_mime in ("image/jpeg", "image/jpg"):
        return "image/jpeg", ".jpg"
    if lowered_mime == "image/webp":
        return "image/webp", ".webp"
    if lowered_mime == "image/gif":
        return "image/gif", ".gif"
    ext = posixpath.splitext((hint_href or "").strip().lower())[1]
    if ext == ".png":
        return "image/png", ".png"
    if ext == ".webp":
        return "image/webp", ".webp"
    if ext == ".gif":
        return "image/gif", ".gif"
    return "image/jpeg", ".jpg"


def _register_lookup_keys(lookup: dict[str, _PackagedImage], item: _PackagedImage, *candidates: str) -> None:
    for raw in candidates:
        if not raw:
            continue
        cleaned = unquote(raw.strip()).replace("\\", "/")
        if not cleaned:
            continue
        variants = {
            cleaned,
            cleaned.lstrip("./"),
            posixpath.normpath(cleaned),
            posixpath.basename(cleaned),
        }
        for variant in variants:
            if variant and variant not in (".", "..") and variant not in lookup:
                lookup[variant] = item


def _build_resource_catalog(doc: BookDocument) -> tuple[list[_PackagedImage], dict[str, _PackagedImage]]:
    packaged: list[_PackagedImage] = []
    lookup: dict[str, _PackagedImage] = {}
    if not doc.resources:
        return packaged, lookup
    seq = 0
    for key, res in doc.resources.items():
        raw_bytes = getattr(res, "data", b"") or b""
        if not raw_bytes:
            continue
        seq += 1
        mime, ext = _detect_image_mime(
            raw_bytes,
            getattr(res, "mime_type", ""),
            getattr(res, "href", ""),
        )
        res_id = f"res_{seq:04d}"
        filename = f"{res_id}{ext}"
        item = _PackagedImage(
            res_id=res_id,
            epub_href=f"images/{filename}",
            md_href=f"assets/{filename}",
            fb2_id=filename,
            mime_type=mime,
            ext=ext,
            data=raw_bytes,
        )
        packaged.append(item)
        _register_lookup_keys(
            lookup,
            item,
            str(key),
            getattr(res, "media_id", ""),
            getattr(res, "href", ""),
        )
    return packaged, lookup


def _resolve_image_ref(raw_href: str, lookup: dict[str, _PackagedImage]) -> _PackagedImage | None:
    if not raw_href or not lookup:
        return None
    parsed = urlsplit(raw_href.strip())
    if parsed.scheme in ("http", "https", "data", "javascript", "vbscript"):
        return None
    path_part = unquote(parsed.path or raw_href).replace("\\", "/").strip()
    for candidate in (
        raw_href.strip(),
        path_part,
        path_part.lstrip("./"),
        posixpath.normpath(path_part),
        posixpath.basename(path_part),
    ):
        if candidate in lookup:
            return lookup[candidate]
    return None


def _sanitize_link_href(raw_href: str) -> str:
    if not raw_href:
        return ""
    cleaned = _clean_xml(raw_href).strip()
    if not cleaned:
        return ""
    parsed = urlsplit(cleaned)
    if parsed.scheme:
        if parsed.scheme.lower() in ("https", "http", "mailto"):
            return cleaned
        return ""
    if cleaned.startswith("#"):
        return cleaned
    return ""


class _SafeRichHtmlParser(HTMLParser):
    """Parse sanitized or raw chapter HTML into safe structured render blocks."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.blocks: list[_RenderBlock] = []
        self._skip_depth = 0
        self._block_kind = "p"
        self._in_pre = False
        self._bold_depth = 0
        self._italic_depth = 0
        self._code_depth = 0
        self._link_stack: list[str] = []
        self._spans: list[InlineSpan] = []

    def _flush_block(self, next_kind: str = "p") -> None:
        if self._spans:
            if self._in_pre or self._block_kind == "code":
                raw_code = "".join(sp.text for sp in self._spans).strip("\r\n")
                if raw_code.strip():
                    self.blocks.append(_RenderBlock(kind="code", text=raw_code))
            else:
                merged = self._normalize_inline_spans(self._spans)
                full_text = "".join(sp.text for sp in merged).strip()
                if full_text:
                    self.blocks.append(
                        _RenderBlock(kind=self._block_kind, text=full_text, spans=tuple(merged))
                    )
        self._spans = []
        self._block_kind = next_kind

    @staticmethod
    def _normalize_inline_spans(spans: list[InlineSpan]) -> list[InlineSpan]:
        cleaned: list[InlineSpan] = []
        for sp in spans:
            txt = sp.text.replace("\xa0", " ")
            txt = "\n".join(_WS_COLLAPSE_RE.sub(" ", part) for part in txt.splitlines())
            if not txt:
                continue
            if (
                cleaned
                and cleaned[-1].bold == sp.bold
                and cleaned[-1].italic == sp.italic
                and cleaned[-1].code == sp.code
                and cleaned[-1].link_href == sp.link_href
            ):
                cleaned[-1] = InlineSpan(
                    text=cleaned[-1].text + txt,
                    bold=sp.bold,
                    italic=sp.italic,
                    code=sp.code,
                    link_href=sp.link_href,
                )
            else:
                cleaned.append(
                    InlineSpan(
                        text=txt,
                        bold=sp.bold,
                        italic=sp.italic,
                        code=sp.code,
                        link_href=sp.link_href,
                    )
                )
        if cleaned:
            first = cleaned[0]
            cleaned[0] = InlineSpan(
                text=first.text.lstrip(),
                bold=first.bold,
                italic=first.italic,
                code=first.code,
                link_href=first.link_href,
            )
            last = cleaned[-1]
            cleaned[-1] = InlineSpan(
                text=last.text.rstrip(),
                bold=last.bold,
                italic=last.italic,
                code=last.code,
                link_href=last.link_href,
            )
        return [sp for sp in cleaned if sp.text]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        if lower in _SKIP_HTML_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        attr_map = {k.lower(): (v or "") for k, v in attrs if k}
        if lower in ("h1", "h2", "h3"):
            self._flush_block(lower)
        elif lower in ("h4", "h5", "h6"):
            self._flush_block("h3")
        elif lower == "blockquote":
            self._flush_block("quote")
        elif lower == "pre":
            self._flush_block("code")
            self._in_pre = True
        elif lower in ("p", "div", "section", "article", "li", "tr", "dt", "dd", "figcaption"):
            next_k = "quote" if self._block_kind == "quote" and lower == "p" else "p"
            self._flush_block(next_k)
        elif lower == "br":
            if self._in_pre:
                self._spans.append(InlineSpan(text="\n"))
            else:
                self._flush_block(self._block_kind)
        elif lower == "hr":
            self._flush_block("p")
            self.blocks.append(_RenderBlock(kind="hr"))
        elif lower == "img":
            src = (
                attr_map.get("src")
                or attr_map.get("data-original")
                or attr_map.get("data-src")
                or ""
            ).strip()
            alt = _clean_xml(attr_map.get("alt") or "").strip()
            if src:
                prev_kind = self._block_kind
                self._flush_block(prev_kind)
                self.blocks.append(_RenderBlock(kind="image", image_href=src, alt=alt))
        elif lower in ("b", "strong"):
            self._bold_depth += 1
        elif lower in ("i", "em"):
            self._italic_depth += 1
        elif lower == "code" and not self._in_pre:
            self._code_depth += 1
        elif lower == "a":
            self._link_stack.append(_sanitize_link_href(attr_map.get("href", "")))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        if self._skip_depth > 0:
            return
        if lower in ("br", "hr", "img"):
            self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if lower in _SKIP_HTML_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth > 0:
            return
        if lower == "pre":
            self._flush_block("p")
            self._in_pre = False
        elif lower in ("h1", "h2", "h3", "h4", "h5", "h6", "blockquote"):
            self._flush_block("p")
        elif lower in ("p", "div", "section", "article", "li", "tr", "dt", "dd", "figcaption"):
            next_k = "quote" if self._block_kind == "quote" and lower == "p" else "p"
            self._flush_block(next_k)
        elif lower in ("b", "strong"):
            self._bold_depth = max(0, self._bold_depth - 1)
        elif lower in ("i", "em"):
            self._italic_depth = max(0, self._italic_depth - 1)
        elif lower == "code" and not self._in_pre:
            self._code_depth = max(0, self._code_depth - 1)
        elif lower == "a":
            if self._link_stack:
                self._link_stack.pop()

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0 or not data:
            return
        cleaned = _clean_xml(data)
        if not cleaned:
            return
        href = self._link_stack[-1] if self._link_stack else ""
        self._spans.append(
            InlineSpan(
                text=cleaned,
                bold=self._bold_depth > 0,
                italic=self._italic_depth > 0,
                code=self._code_depth > 0,
                link_href=href,
            )
        )

    def finalize(self) -> list[_RenderBlock]:
        self._flush_block("p")
        return self.blocks


def _strip_leading_indent(text: str) -> str:
    return text.lstrip(" \t\u3000\xa0")


def _block_from_ast_node(node: BlockNode) -> list[_RenderBlock]:
    kind = node.kind
    if kind == "hr":
        return [_RenderBlock(kind="hr")]
    if kind == "image":
        if node.image_href:
            return [_RenderBlock(kind="image", image_href=node.image_href, alt=_clean_xml(node.text).strip())]
        return []
    if kind == "code":
        raw_code = _clean_xml(node.text or "".join(sp.text for sp in node.spans)).strip("\r\n")
        return [_RenderBlock(kind="code", text=raw_code)] if raw_code.strip() else []
    if node.spans:
        spans = tuple(
            InlineSpan(
                text=_clean_xml(sp.text),
                bold=sp.bold,
                italic=sp.italic,
                code=sp.code,
                link_href=_sanitize_link_href(sp.link_href),
            )
            for sp in node.spans
            if _clean_xml(sp.text)
        )
        full = "".join(sp.text for sp in spans).strip()
        return [_RenderBlock(kind=kind, text=full, spans=spans)] if full else []
    lines = [
        _strip_leading_indent(_clean_xml(line).strip())
        for line in (node.text or "").splitlines()
    ]
    lines = [line for line in lines if line]
    return [_RenderBlock(kind=kind, text=line) for line in lines]


def _extract_chapter_blocks(chapter: ChapterNode, seq_num: int) -> list[_RenderBlock]:
    blocks: list[_RenderBlock] = []
    if chapter.blocks:
        for b_node in chapter.blocks:
            blocks.extend(_block_from_ast_node(b_node))
    elif chapter.content_html and chapter.content_html.strip():
        parser = _SafeRichHtmlParser()
        parser.feed(chapter.content_html)
        parser.close()
        blocks = parser.finalize()
        if not blocks:
            for para in chapter.plain_paragraphs():
                cleaned = _strip_leading_indent(_clean_xml(para).strip())
                if cleaned:
                    blocks.append(_RenderBlock(kind="p", text=cleaned))
    else:
        for para in chapter.plain_paragraphs():
            cleaned = _strip_leading_indent(_clean_xml(para).strip())
            if cleaned:
                blocks.append(_RenderBlock(kind="p", text=cleaned))

    if len(blocks) > 1 and blocks[0].kind in ("h1", "h2", "h3", "p"):
        first_txt = _strip_leading_indent(blocks[0].text).strip()
        raw_title = (chapter.title or "").strip()
        eink_title = _format_eink_chapter_header(seq_num, raw_title)
        if first_txt and first_txt in (raw_title, eink_title):
            if blocks[0].kind in ("h1", "h2", "h3") or first_txt == raw_title:
                blocks = blocks[1:]
    return blocks


def _group_chapter_annotations(
    chapters: list[ChapterNode],
    annotations: list[AnnotationItem] | None,
) -> dict[int, list[AnnotationItem]]:
    grouped: dict[int, list[AnnotationItem]] = {}
    if not annotations or not chapters:
        return grouped
    index_to_pos: dict[int, int] = {}
    for pos, ch in enumerate(chapters):
        if ch.index not in index_to_pos:
            index_to_pos[ch.index] = pos
    sorted_items = sorted(
        annotations,
        key=lambda a: (a.chapter_index, a.page_index, a.start_offset, a.created_at),
    )
    for item in sorted_items:
        if not (item.quote_text or item.note_text):
            continue
        pos = index_to_pos.get(item.chapter_index)
        if pos is None:
            if 0 <= item.chapter_index < len(chapters):
                pos = item.chapter_index
            else:
                pos = len(chapters) - 1
        grouped.setdefault(pos, []).append(item)
    return grouped


def _render_spans_xhtml(block: _RenderBlock) -> str:
    if not block.spans:
        return _xml_esc(_strip_leading_indent(block.text))
    parts: list[str] = []
    for idx, sp in enumerate(block.spans):
        txt = _strip_leading_indent(sp.text) if idx == 0 else sp.text
        if not txt:
            continue
        frag = _xml_esc(txt)
        if sp.code:
            frag = f"<code>{frag}</code>"
        if sp.bold:
            frag = f"<strong>{frag}</strong>"
        if sp.italic:
            frag = f"<em>{frag}</em>"
        if sp.link_href:
            frag = f'<a href="{_xml_esc(sp.link_href)}">{frag}</a>'
        parts.append(frag)
    return "".join(parts)


def _render_spans_markdown(block: _RenderBlock) -> str:
    if not block.spans:
        return _strip_leading_indent(_clean_xml(block.text))
    parts: list[str] = []
    for idx, sp in enumerate(block.spans):
        txt = _strip_leading_indent(sp.text) if idx == 0 else sp.text
        txt = _clean_xml(txt)
        if not txt:
            continue
        frag = txt
        if sp.code:
            tick = "``" if "`" in frag else "`"
            frag = f"{tick}{frag}{tick}"
        else:
            if sp.bold and sp.italic:
                frag = f"***{frag}***"
            elif sp.bold:
                frag = f"**{frag}**"
            elif sp.italic:
                frag = f"*{frag}*"
        if sp.link_href:
            frag = f"[{frag}]({sp.link_href})"
        parts.append(frag)
    return "".join(parts)


def _render_spans_fb2(block: _RenderBlock) -> str:
    if not block.spans:
        return _xml_esc(_strip_leading_indent(block.text))
    parts: list[str] = []
    for idx, sp in enumerate(block.spans):
        txt = _strip_leading_indent(sp.text) if idx == 0 else sp.text
        if not txt:
            continue
        frag = _xml_esc(txt)
        if sp.code:
            frag = f"<code>{frag}</code>"
        if sp.bold:
            frag = f"<strong>{frag}</strong>"
        if sp.italic:
            frag = f"<emphasis>{frag}</emphasis>"
        parts.append(frag)
    return "".join(parts)


def _yaml_quote(value: str) -> str:
    cleaned = _clean_xml(value or "").strip()
    escaped = (
        cleaned.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\r\n", "\\n")
        .replace("\r", "\\n")
        .replace("\n", "\\n")
    )
    return f'"{escaped}"'


def _gfm_slug(heading: str, used: dict[str, int]) -> str:
    base = _clean_xml(heading).strip().lower()
    base = _GFM_SLUG_STRIP_RE.sub("", base).strip().replace(" ", "-")
    if not base:
        base = "section"
    count = used.get(base, 0)
    used[base] = count + 1
    return base if count == 0 else f"{base}-{count}"


def _category_display(raw_cat: str) -> str:
    cleaned = _clean_txt(raw_cat or "").strip()
    if not cleaned:
        return ""
    return CATEGORY_LABELS.get(cleaned.lower(), cleaned)


# ---------------------------------------------------------------------------
# 1. TXT Exporter
# ---------------------------------------------------------------------------

def export_txt(
    doc: BookDocument,
    out_path: Path | str,
    *,
    options: ExportOptions | None = None,
    annotations: list[AnnotationItem] | None = None,
    progress_cb: Callable | None = None,
    cancel=None,
    protected_paths: Iterable[Path | str] | None = None,
) -> Path:
    """Export ``BookDocument`` to an e-ink-friendly plain-text ``.txt`` file."""
    _check_cancel(cancel)
    opts = options or ExportOptions(fmt="txt")
    encoding = _resolve_txt_encoding(opts.txt_encoding)
    nl = _resolve_line_ending(opts.line_ending)
    indent = "\u3000\u3000" if opts.indent_paragraphs else ""

    meta = doc.metadata
    chapters = _effective_chapters(doc)
    ann_map = _group_chapter_annotations(chapters, annotations) if opts.include_annotations else {}
    total_steps = len(chapters) + 1

    title = _clean_txt(meta.title or "").strip() or "未命名书籍"
    lines: list[str] = [f"《{title}》"]
    if meta.subtitle and _clean_txt(meta.subtitle).strip():
        lines.append(f"副标题：{_clean_txt(meta.subtitle).strip()}")
    lines.append(f"作者：{_clean_txt(meta.authors_display)}")
    cat_label = _category_display(meta.category)
    if cat_label:
        lines.append(f"分类：{cat_label}")
    if meta.publisher and _clean_txt(meta.publisher).strip():
        lines.append(f"出版社：{_clean_txt(meta.publisher).strip()}")
    if meta.pub_year and _clean_txt(meta.pub_year).strip():
        lines.append(f"出版年份：{_clean_txt(meta.pub_year).strip()}")
    if meta.isbn and _clean_txt(meta.isbn).strip():
        lines.append(f"ISBN：{_clean_txt(meta.isbn).strip()}")
    source_parts = [
        _clean_txt(part).strip()
        for part in (meta.source_name, meta.source_url)
        if part and _clean_txt(part).strip()
    ]
    if source_parts:
        lines.append(f"来源：{' · '.join(source_parts)}")
    total_words = doc.total_words()
    if total_words > 0:
        lines.append(f"字数：{total_words}")
    if meta.description and _clean_txt(meta.description).strip():
        lines.append("")
        lines.append("【内容简介】")
        for desc_line in _clean_txt(meta.description).splitlines():
            stripped = _strip_leading_indent(desc_line.strip())
            if stripped:
                lines.append(f"{indent}{stripped}")

    std_headers = [
        _format_eink_chapter_header(idx, ch.title)
        for idx, ch in enumerate(chapters, start=1)
    ]

    if opts.include_toc:
        lines.append("")
        lines.append("=" * 36)
        lines.append("目录")
        lines.append("-" * 36)
        for header in std_headers:
            lines.append(header)
        lines.append("=" * 36)

    for pos, (chapter, std_header) in enumerate(zip(chapters, std_headers, strict=True)):
        _check_cancel(cancel)
        seq_num = pos + 1
        lines.append("")
        lines.append("")
        lines.append(std_header)
        lines.append("")

        blocks = _extract_chapter_blocks(chapter, seq_num)
        para_written = False
        for blk in blocks:
            if blk.kind == "hr":
                lines.append("----------------")
                para_written = True
            elif blk.kind == "image":
                if blk.alt:
                    lines.append(f"{indent}[插图：{_clean_txt(blk.alt)}]")
                    para_written = True
            elif blk.kind == "code":
                for code_line in _clean_txt(blk.text).splitlines():
                    lines.append(f"    {code_line.rstrip()}")
                para_written = True
            else:
                clean_p = _strip_leading_indent(_clean_txt(blk.text).strip())
                if clean_p:
                    prefix = "    " if blk.kind == "quote" else indent
                    lines.append(f"{prefix}{clean_p}")
                    para_written = True

        if not para_written:
            lines.append(f"{indent}（本章暂无正文）")

        chapter_anns = ann_map.get(pos, ())
        if chapter_anns:
            lines.append("")
            lines.append("【本章批注与高亮】")
            for ann_idx, ann in enumerate(chapter_anns, start=1):
                quote = _clean_txt(ann.quote_text or "").strip()
                note = _clean_txt(ann.note_text or "").strip()
                if quote:
                    lines.append(f"{indent}{ann_idx}. 「{quote}」")
                if note:
                    prefix = f"{indent}   " if quote else f"{indent}{ann_idx}. "
                    lines.append(f"{prefix}笔记：{note}")

        _notify_progress(progress_cb, seq_num, total_steps, std_header)

    lines.append("")
    full_text = _normalize_newlines("\n".join(lines), nl)
    encode_errors = "replace" if encoding == "gb18030" else "replace"
    payload = full_text.encode(encoding, errors=encode_errors)

    def _validate_txt(tmp: Path) -> None:
        validate_ebook_file(tmp, "txt", cancel=cancel)

    result = _atomic_write_bytes(
        out_path,
        payload,
        cancel=cancel,
        validator=_validate_txt,
        protected_paths=protected_paths,
    )
    _notify_progress(progress_cb, total_steps, total_steps, title)
    return result


# ---------------------------------------------------------------------------
# 2. EPUB 3.2 + EPUB 2.0 NCX Dual-Compatible Exporter
# ---------------------------------------------------------------------------

def _build_epub_stylesheet(opts: ExportOptions) -> str:
    indent_em = "2em" if opts.indent_paragraphs else "0"
    line_height = max(1.2, min(2.6, float(opts.line_spacing or 1.75)))
    return (
        "@charset \"UTF-8\";\n"
        "html, body {\n"
        "  margin: 0;\n"
        "  padding: 0;\n"
        "  font-family: \"Songti SC\", \"Source Han Serif SC\", \"Noto Serif CJK SC\", "
        "\"SimSun\", Georgia, serif;\n"
        f"  line-height: {line_height:.2f};\n"
        "  color: #1c1917;\n"
        "  background-color: transparent;\n"
        "  word-wrap: break-word;\n"
        "  overflow-wrap: break-word;\n"
        "}\n"
        "h1, h2, h3 {\n"
        "  font-family: \"PingFang SC\", \"Microsoft YaHei\", \"Noto Sans CJK SC\", sans-serif;\n"
        "  line-height: 1.35;\n"
        "  font-weight: 600;\n"
        "  text-indent: 0;\n"
        "}\n"
        "h1 {\n"
        "  font-size: 1.4em;\n"
        "  margin: 1.2em 0 0.9em 0;\n"
        "  padding-bottom: 0.35em;\n"
        "  border-bottom: 1px solid #d6cfc0;\n"
        "}\n"
        "h2 {\n"
        "  font-size: 1.2em;\n"
        "  margin: 1.1em 0 0.6em 0;\n"
        "}\n"
        "h3 {\n"
        "  font-size: 1.08em;\n"
        "  margin: 0.9em 0 0.5em 0;\n"
        "}\n"
        "p {\n"
        f"  text-indent: {indent_em};\n"
        "  margin: 0.45em 0;\n"
        "  text-align: justify;\n"
        "}\n"
        "blockquote {\n"
        "  margin: 0.8em 0 0.8em 1em;\n"
        "  padding: 0.3em 0.8em;\n"
        "  border-left: 3px solid #a1a1aa;\n"
        "  color: #52525b;\n"
        "}\n"
        "blockquote p {\n"
        "  text-indent: 0;\n"
        "}\n"
        "pre {\n"
        "  margin: 0.8em 0;\n"
        "  padding: 0.7em;\n"
        "  overflow-x: auto;\n"
        "  white-space: pre-wrap;\n"
        "  background-color: #f4f4f5;\n"
        "  border-radius: 4px;\n"
        "  font-family: Consolas, \"Liberation Mono\", Menlo, monospace;\n"
        "  font-size: 0.9em;\n"
        "}\n"
        "code {\n"
        "  font-family: Consolas, \"Liberation Mono\", Menlo, monospace;\n"
        "  font-size: 0.9em;\n"
        "}\n"
        "hr {\n"
        "  border: none;\n"
        "  border-top: 1px solid #d6cfc0;\n"
        "  margin: 1.4em 20%;\n"
        "}\n"
        "figure, .cover-box {\n"
        "  margin: 1em 0;\n"
        "  text-align: center;\n"
        "  text-indent: 0;\n"
        "}\n"
        "img {\n"
        "  max-width: 100%;\n"
        "  height: auto;\n"
        "}\n"
        "nav#toc ol {\n"
        "  padding-left: 1.4em;\n"
        "}\n"
        "nav#toc li {\n"
        "  margin: 0.35em 0;\n"
        "}\n"
        "nav#toc a {\n"
        "  color: inherit;\n"
        "  text-decoration: none;\n"
        "}\n"
        ".annotations {\n"
        "  margin-top: 1.8em;\n"
        "  padding-top: 0.9em;\n"
        "  border-top: 1px dashed #a1a1aa;\n"
        "}\n"
        ".annotation-card {\n"
        "  margin: 0.65em 0;\n"
        "  padding: 0.55em 0.75em;\n"
        "  border-left: 3px solid #c9b99a;\n"
        "  background-color: rgba(161, 161, 170, 0.08);\n"
        "}\n"
        ".annotation-card p {\n"
        "  text-indent: 0;\n"
        "  margin: 0.25em 0;\n"
        "}\n"
        "@media (prefers-color-scheme: dark) {\n"
        "  html, body {\n"
        "    color: #e4e4e7;\n"
        "  }\n"
        "  h1, hr {\n"
        "    border-color: #3f3f46;\n"
        "  }\n"
        "  blockquote {\n"
        "    color: #a1a1aa;\n"
        "    border-left-color: #52525b;\n"
        "  }\n"
        "  pre {\n"
        "    background-color: #18181b;\n"
        "  }\n"
        "}\n"
    )


def _xhtml_envelope(title: str, lang: str, body_inner: str, *, with_epub_ns: bool = False) -> bytes:
    safe_lang = _xml_esc((lang or "zh").strip() or "zh")
    epub_ns = ' xmlns:epub="http://www.idpf.org/2007/ops"' if with_epub_ns else ""
    doc_xml = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        f'<html xmlns="http://www.w3.org/1999/xhtml"{epub_ns} xml:lang="{safe_lang}" lang="{safe_lang}">\n'
        "<head>\n"
        '  <meta charset="utf-8"/>\n'
        f"  <title>{_xml_esc(title)}</title>\n"
        '  <link rel="stylesheet" type="text/css" href="style.css"/>\n'
        "</head>\n"
        "<body>\n"
        f"{body_inner}"
        "</body>\n"
        "</html>\n"
    )
    raw = doc_xml.encode("utf-8")
    _assert_strict_xml(raw, f"XHTML({title})")
    return raw


def _render_chapter_xhtml_body(
    heading: str,
    blocks: list[_RenderBlock],
    img_lookup: dict[str, _PackagedImage],
    chapter_anns: list[AnnotationItem],
) -> str:
    out: list[str] = [
        '<section class="chapter">\n',
        f"  <h1>{_xml_esc(heading)}</h1>\n",
    ]
    wrote_content = False
    for blk in blocks:
        if blk.kind == "hr":
            out.append("  <hr/>\n")
            wrote_content = True
        elif blk.kind == "image":
            pkg = _resolve_image_ref(blk.image_href, img_lookup)
            if pkg is not None:
                alt = _xml_esc(blk.alt or "插图")
                out.append(f'  <figure><img src="{_xml_esc(pkg.epub_href)}" alt="{alt}"/></figure>\n')
                wrote_content = True
            elif blk.alt:
                out.append(f"  <p>[插图：{_xml_esc(blk.alt)}]</p>\n")
                wrote_content = True
        elif blk.kind == "code":
            out.append(f"  <pre><code>{_xml_esc(blk.text)}</code></pre>\n")
            wrote_content = True
        elif blk.kind == "quote":
            out.append(f"  <blockquote><p>{_render_spans_xhtml(blk)}</p></blockquote>\n")
            wrote_content = True
        elif blk.kind in ("h1", "h2", "h3"):
            tag = "h2" if blk.kind == "h1" else blk.kind
            out.append(f"  <{tag}>{_render_spans_xhtml(blk)}</{tag}>\n")
            wrote_content = True
        else:
            rendered = _render_spans_xhtml(blk)
            if rendered:
                out.append(f"  <p>{rendered}</p>\n")
                wrote_content = True

    if not wrote_content:
        out.append("  <p>（本章暂无正文）</p>\n")

    if chapter_anns:
        out.append('  <aside class="annotations">\n')
        out.append("    <h2>本章批注与高亮</h2>\n")
        for ann in chapter_anns:
            quote = _clean_xml(ann.quote_text or "").strip()
            note = _clean_xml(ann.note_text or "").strip()
            out.append('    <div class="annotation-card">\n')
            if quote:
                out.append(f"      <p>「{_xml_esc(quote)}」</p>\n")
            if note:
                out.append(f"      <p><strong>笔记：</strong>{_xml_esc(note)}</p>\n")
            out.append("    </div>\n")
        out.append("  </aside>\n")

    out.append("</section>\n")
    return "".join(out)


def _zip_write_member(
    zf: zipfile.ZipFile,
    arcname: str,
    data: bytes,
    *,
    compress_type: int = zipfile.ZIP_DEFLATED,
) -> None:
    info = zipfile.ZipInfo(arcname, date_time=(2026, 1, 1, 0, 0, 0))
    info.compress_type = compress_type
    info.extra = b""
    info.comment = b""
    info.create_system = 3
    info.external_attr = 0o100644 << 16
    zf.writestr(info, data, compress_type=compress_type)


def export_epub(
    doc: BookDocument,
    out_path: Path | str,
    *,
    options: ExportOptions | None = None,
    annotations: list[AnnotationItem] | None = None,
    progress_cb: Callable | None = None,
    cancel=None,
    protected_paths: Iterable[Path | str] | None = None,
) -> Path:
    """Export ``BookDocument`` as a pure-Python OCF EPUB 3.2 + EPUB 2.0 NCX archive."""
    _check_cancel(cancel)
    opts = options or ExportOptions(fmt="epub")
    meta = doc.metadata
    lang = (_clean_xml(meta.language or "zh").strip() or "zh")
    book_title = _clean_xml(meta.title or "").strip() or "未命名书籍"
    book_uuid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"urn:ebook:{meta.stable_book_id()}"))
    uid_urn = f"urn:uuid:{book_uuid}"

    chapters = _effective_chapters(doc)
    ann_map = _group_chapter_annotations(chapters, annotations) if opts.include_annotations else {}
    packaged_imgs, img_lookup = _build_resource_catalog(doc)

    has_cover = bool(opts.include_cover and meta.cover_bytes)
    cover_filename = ""
    cover_mime = ""
    if has_cover:
        cover_mime, cover_ext = _detect_image_mime(meta.cover_bytes, meta.cover_mime)
        cover_filename = f"cover{cover_ext}"

    total_steps = len(chapters) + 2

    container_xml = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">\n'
        "  <rootfiles>\n"
        '    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>\n'
        "  </rootfiles>\n"
        "</container>\n"
    ).encode("utf-8")
    _assert_strict_xml(container_xml, "container.xml")

    style_bytes = _build_epub_stylesheet(opts).encode("utf-8")

    chapter_entries: list[tuple[str, str, str, bytes]] = []
    for pos, chapter in enumerate(chapters):
        _check_cancel(cancel)
        seq_num = pos + 1
        item_id = f"ch_{seq_num:04d}"
        href = f"{item_id}.xhtml"
        heading = _display_chapter_title(seq_num, chapter.title)
        blocks = _extract_chapter_blocks(chapter, seq_num)
        body_inner = _render_chapter_xhtml_body(
            heading,
            blocks,
            img_lookup,
            ann_map.get(pos, []),
        )
        xhtml_bytes = _xhtml_envelope(heading, lang, body_inner)
        chapter_entries.append((item_id, href, heading, xhtml_bytes))
        _notify_progress(progress_cb, seq_num, total_steps, heading)

    nav_items_xml = "".join(
        f'      <li><a href="{_xml_esc(href)}">{_xml_esc(heading)}</a></li>\n'
        for _, href, heading, _ in chapter_entries
    )
    nav_body = (
        '<nav epub:type="toc" id="toc">\n'
        "  <h1>目录</h1>\n"
        "  <ol>\n"
        f"{nav_items_xml}"
        "  </ol>\n"
        "</nav>\n"
    )
    nav_bytes = _xhtml_envelope("目录", lang, nav_body, with_epub_ns=True)

    ncx_points: list[str] = []
    play_order = 1
    if has_cover:
        ncx_points.append(
            f'    <navPoint id="navPoint-cover" playOrder="{play_order}">\n'
            "      <navLabel><text>封面</text></navLabel>\n"
            '      <content src="cover.xhtml"/>\n'
            "    </navPoint>\n"
        )
        play_order += 1
    for item_id, href, heading, _ in chapter_entries:
        ncx_points.append(
            f'    <navPoint id="navPoint-{item_id}" playOrder="{play_order}">\n'
            f"      <navLabel><text>{_xml_esc(heading)}</text></navLabel>\n"
            f'      <content src="{_xml_esc(href)}"/>\n'
            "    </navPoint>\n"
        )
        play_order += 1

    ncx_bytes = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">\n'
        "  <head>\n"
        f'    <meta name="dtb:uid" content="{_xml_esc(uid_urn)}"/>\n'
        '    <meta name="dtb:depth" content="1"/>\n'
        '    <meta name="dtb:totalPageCount" content="0"/>\n'
        '    <meta name="dtb:maxPageNumber" content="0"/>\n'
        "  </head>\n"
        f"  <docTitle><text>{_xml_esc(book_title)}</text></docTitle>\n"
        f"  <docAuthor><text>{_xml_esc(meta.authors_display)}</text></docAuthor>\n"
        "  <navMap>\n"
        f"{''.join(ncx_points)}"
        "  </navMap>\n"
        "</ncx>\n"
    ).encode("utf-8")
    _assert_strict_xml(ncx_bytes, "toc.ncx")

    modified_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    meta_lines: list[str] = [
        f'    <dc:identifier id="book-id">{_xml_esc(uid_urn)}</dc:identifier>\n',
        f"    <dc:title>{_xml_esc(book_title)}</dc:title>\n",
        f"    <dc:language>{_xml_esc(lang)}</dc:language>\n",
    ]
    authors = meta.authors if meta.authors else ("佚名",)
    for author in authors:
        if _clean_xml(author).strip():
            meta_lines.append(f"    <dc:creator>{_xml_esc(author.strip())}</dc:creator>\n")
    if meta.isbn and _clean_xml(meta.isbn).strip():
        meta_lines.append(f"    <dc:identifier>{_xml_esc(meta.isbn.strip())}</dc:identifier>\n")
    if meta.publisher and _clean_xml(meta.publisher).strip():
        meta_lines.append(f"    <dc:publisher>{_xml_esc(meta.publisher.strip())}</dc:publisher>\n")
    if meta.pub_year and _clean_xml(meta.pub_year).strip():
        meta_lines.append(f"    <dc:date>{_xml_esc(meta.pub_year.strip())}</dc:date>\n")
    cat_label = _category_display(meta.category)
    if cat_label:
        meta_lines.append(f"    <dc:subject>{_xml_esc(cat_label)}</dc:subject>\n")
    if meta.description and _clean_xml(meta.description).strip():
        meta_lines.append(f"    <dc:description>{_xml_esc(meta.description.strip())}</dc:description>\n")
    meta_lines.append(f'    <meta property="dcterms:modified">{modified_iso}</meta>\n')
    if has_cover:
        meta_lines.append('    <meta name="cover" content="cover-image"/>\n')

    manifest_lines: list[str] = [
        '    <item id="style" href="style.css" media-type="text/css"/>\n',
        '    <item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>\n',
        '    <item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>\n',
    ]
    spine_lines: list[str] = []

    cover_xhtml_bytes = b""
    if has_cover:
        manifest_lines.append(
            f'    <item id="cover-image" href="{_xml_esc(cover_filename)}" '
            f'media-type="{_xml_esc(cover_mime)}" properties="cover-image"/>\n'
        )
        manifest_lines.append(
            '    <item id="cover-page" href="cover.xhtml" media-type="application/xhtml+xml"/>\n'
        )
        spine_lines.append('    <itemref idref="cover-page"/>\n')
        cover_body = (
            '<div class="cover-box">\n'
            f'  <img src="{_xml_esc(cover_filename)}" alt="封面"/>\n'
            "</div>\n"
        )
        cover_xhtml_bytes = _xhtml_envelope("封面", lang, cover_body)

    if opts.include_toc:
        spine_lines.append('    <itemref idref="nav"/>\n')

    for item_id, href, _, _ in chapter_entries:
        manifest_lines.append(
            f'    <item id="{item_id}" href="{_xml_esc(href)}" media-type="application/xhtml+xml"/>\n'
        )
        spine_lines.append(f'    <itemref idref="{item_id}"/>\n')

    for pkg_img in packaged_imgs:
        manifest_lines.append(
            f'    <item id="{pkg_img.res_id}" href="{_xml_esc(pkg_img.epub_href)}" '
            f'media-type="{_xml_esc(pkg_img.mime_type)}"/>\n'
        )

    opf_bytes = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<package xmlns="http://www.idpf.org/2007/opf" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" '
        'version="3.0" unique-identifier="book-id">\n'
        "  <metadata>\n"
        f"{''.join(meta_lines)}"
        "  </metadata>\n"
        "  <manifest>\n"
        f"{''.join(manifest_lines)}"
        "  </manifest>\n"
        '  <spine toc="ncx">\n'
        f"{''.join(spine_lines)}"
        "  </spine>\n"
        "</package>\n"
    ).encode("utf-8")
    _assert_strict_xml(opf_bytes, "content.opf")

    with _owned_sibling_temp(out_path) as handle:
        _check_cancel(cancel)
        with zipfile.ZipFile(
            handle.path,
            mode="w",
            compression=zipfile.ZIP_DEFLATED,
            allowZip64=False,
        ) as zf:
            # Entry 0 MUST be uncompressed "mimetype" with zero extra bytes.
            _zip_write_member(
                zf,
                "mimetype",
                b"application/epub+zip",
                compress_type=zipfile.ZIP_STORED,
            )
            _zip_write_member(zf, "META-INF/container.xml", container_xml)
            _zip_write_member(zf, "OEBPS/style.css", style_bytes)
            if has_cover:
                _zip_write_member(zf, f"OEBPS/{cover_filename}", meta.cover_bytes)
                _zip_write_member(zf, "OEBPS/cover.xhtml", cover_xhtml_bytes)
            for pkg_img in packaged_imgs:
                _zip_write_member(zf, f"OEBPS/{pkg_img.epub_href}", pkg_img.data)
            for _, href, _, xhtml_bytes in chapter_entries:
                _check_cancel(cancel)
                _zip_write_member(zf, f"OEBPS/{href}", xhtml_bytes)
            _zip_write_member(zf, "OEBPS/nav.xhtml", nav_bytes)
            _zip_write_member(zf, "OEBPS/toc.ncx", ncx_bytes)
            _zip_write_member(zf, "OEBPS/content.opf", opf_bytes)

        _check_cancel(cancel)
        validate_ebook_file(handle.path, "epub", cancel=cancel)
        _notify_progress(progress_cb, total_steps - 1, total_steps, "EPUB 结构校验通过")
        saved = _publish_owned_temp(handle, protected_paths=protected_paths, cancel=cancel)
        _notify_progress(progress_cb, total_steps, total_steps, book_title)
        return saved


# ---------------------------------------------------------------------------
# 3. Markdown Exporter (.md standalone or .zip bundle with assets/*)
# ---------------------------------------------------------------------------

def export_markdown(
    doc: BookDocument,
    out_path: Path | str,
    *,
    options: ExportOptions | None = None,
    annotations: list[AnnotationItem] | None = None,
    progress_cb: Callable | None = None,
    cancel=None,
    protected_paths: Iterable[Path | str] | None = None,
) -> Path:
    """Export ``BookDocument`` to Markdown (standalone ``.md`` or ``.zip`` with ``assets/*``)."""
    _check_cancel(cancel)
    opts = options or ExportOptions(fmt="md")
    nl = _resolve_line_ending(opts.line_ending)
    meta = doc.metadata
    chapters = _effective_chapters(doc)
    ann_map = _group_chapter_annotations(chapters, annotations) if opts.include_annotations else {}
    packaged_imgs, img_lookup = _build_resource_catalog(doc)

    target_path = Path(os.fspath(out_path))
    has_cover = bool(opts.include_cover and meta.cover_bytes)
    bundle_zip = target_path.suffix.lower() == ".zip"

    book_title = _clean_xml(meta.title or "").strip() or "未命名书籍"
    authors = meta.authors if meta.authors else ("佚名",)
    cat_label = _category_display(meta.category)
    total_words = doc.total_words()
    total_steps = len(chapters) + 1

    md_lines: list[str] = [
        "---",
        f"title: {_yaml_quote(book_title)}",
        "authors:",
    ]
    for author in authors:
        md_lines.append(f"  - {_yaml_quote(author)}")
    md_lines.extend([
        f"isbn: {_yaml_quote(meta.isbn)}",
        f"category: {_yaml_quote(cat_label)}",
        f"year: {_yaml_quote(meta.pub_year)}",
        f"words: {total_words}",
        "---",
        "",
        f"# {book_title}",
        "",
        f"- **作者**：{_clean_xml(meta.authors_display)}",
    ])
    if cat_label:
        md_lines.append(f"- **分类**：{cat_label}")
    if meta.publisher and _clean_xml(meta.publisher).strip():
        md_lines.append(f"- **出版社**：{_clean_xml(meta.publisher).strip()}")
    if meta.pub_year and _clean_xml(meta.pub_year).strip():
        md_lines.append(f"- **出版年份**：{_clean_xml(meta.pub_year).strip()}")
    if meta.isbn and _clean_xml(meta.isbn).strip():
        md_lines.append(f"- **ISBN**：{_clean_xml(meta.isbn).strip()}")
    if total_words > 0:
        md_lines.append(f"- **字数**：{total_words}")

    cover_asset_rel = ""
    if has_cover and bundle_zip:
        _, cover_ext = _detect_image_mime(meta.cover_bytes, meta.cover_mime)
        cover_asset_rel = f"assets/cover{cover_ext}"
        md_lines.extend(["", f"![封面]({cover_asset_rel})"])

    if meta.description and _clean_xml(meta.description).strip():
        md_lines.extend(["", "## 内容简介", ""])
        for line in _clean_xml(meta.description).splitlines():
            stripped = _strip_leading_indent(line.strip())
            if stripped:
                md_lines.append(f"> {stripped}")

    slug_used: dict[str, int] = {}
    _gfm_slug(book_title, slug_used)
    if meta.description and _clean_xml(meta.description).strip():
        _gfm_slug("内容简介", slug_used)
    if opts.include_toc:
        _gfm_slug("目录", slug_used)

    chapter_headings: list[tuple[str, str]] = []
    for idx, ch in enumerate(chapters, start=1):
        heading = _display_chapter_title(idx, ch.title)
        slug = _gfm_slug(heading, slug_used)
        chapter_headings.append((heading, slug))

    if opts.include_toc:
        md_lines.extend(["", "## 目录", ""])
        for heading, slug in chapter_headings:
            md_lines.append(f"- [{heading}](#{slug})")

    for pos, (chapter, (heading, _)) in enumerate(zip(chapters, chapter_headings, strict=True)):
        _check_cancel(cancel)
        seq_num = pos + 1
        md_lines.extend(["", "---", "", f"# {heading}", ""])

        blocks = _extract_chapter_blocks(chapter, seq_num)
        wrote_any = False
        for blk in blocks:
            if blk.kind == "hr":
                md_lines.extend(["---", ""])
                wrote_any = True
            elif blk.kind == "image":
                pkg = _resolve_image_ref(blk.image_href, img_lookup)
                alt = _clean_xml(blk.alt or "插图")
                if pkg is not None and bundle_zip:
                    md_lines.extend([f"![{alt}]({pkg.md_href})", ""])
                    wrote_any = True
                elif alt:
                    md_lines.extend([f"*[插图：{alt}]*", ""])
                    wrote_any = True
            elif blk.kind == "code":
                fence = "````" if "```" in blk.text else "```"
                md_lines.extend([fence, _clean_xml(blk.text), fence, ""])
                wrote_any = True
            elif blk.kind == "quote":
                md_lines.extend([f"> {_render_spans_markdown(blk)}", ""])
                wrote_any = True
            elif blk.kind in ("h1", "h2", "h3"):
                hashes = "##" if blk.kind in ("h1", "h2") else "###"
                md_lines.extend([f"{hashes} {_render_spans_markdown(blk)}", ""])
                wrote_any = True
            else:
                text_md = _render_spans_markdown(blk)
                if text_md:
                    md_lines.extend([text_md, ""])
                    wrote_any = True

        if not wrote_any:
            md_lines.extend(["*（本章暂无正文）*", ""])

        chapter_anns = ann_map.get(pos, [])
        if chapter_anns:
            md_lines.extend(["### 本章批注与高亮", ""])
            for ann in chapter_anns:
                quote = _clean_xml(ann.quote_text or "").strip()
                note = _clean_xml(ann.note_text or "").strip()
                color_name = _COLOR_LABELS.get(ann.color_key, "暖沙")
                if quote:
                    md_lines.append(f"> 「{quote}」 *({color_name})*")
                if quote and note:
                    md_lines.append(">")
                if note:
                    md_lines.append(f"> **笔记**：{note}")
                md_lines.append("")

        _notify_progress(progress_cb, seq_num, total_steps, heading)

    md_bytes = _normalize_newlines("\n".join(md_lines).rstrip() + "\n", nl).encode("utf-8")

    if bundle_zip:
        with _owned_sibling_temp(out_path) as handle:
            _check_cancel(cancel)
            with zipfile.ZipFile(handle.path, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
                _zip_write_member(zf, "book.md", md_bytes)
                if has_cover and cover_asset_rel:
                    _zip_write_member(zf, cover_asset_rel, meta.cover_bytes)
                for pkg_img in packaged_imgs:
                    _zip_write_member(zf, pkg_img.md_href, pkg_img.data)
            _validate_markdown_zip_temp_file(handle.path, cancel=cancel)
            saved = _publish_owned_temp(handle, protected_paths=protected_paths, cancel=cancel)
            _notify_progress(progress_cb, total_steps, total_steps, book_title)
            return saved

    result = _atomic_write_bytes(
        out_path,
        md_bytes,
        cancel=cancel,
        validator=lambda tmp: _validate_text_temp_file(tmp, min_bytes=8, cancel=cancel),
        protected_paths=protected_paths,
    )
    _notify_progress(progress_cb, total_steps, total_steps, book_title)
    return result


# ---------------------------------------------------------------------------
# 4. Single-File Offline HTML5 Reader Exporter
# ---------------------------------------------------------------------------

def _build_html5_reader_css(opts: ExportOptions) -> str:
    indent_em = "2em" if opts.indent_paragraphs else "0"
    line_height = max(1.2, min(2.6, float(opts.line_spacing or 1.75)))
    font_px = max(13, min(28, round(float(opts.font_size_pt or 11.5) * 1.45)))
    return (
        ":root {\n"
        "  --bg: #f4efe4;\n"
        "  --surface: #fbf8f1;\n"
        "  --fg: #1c1917;\n"
        "  --muted: #6b6356;\n"
        "  --border: #d6cfc0;\n"
        "  --accent: #524b3e;\n"
        "  --code-bg: #ebe4d5;\n"
        "}\n"
        "@media (prefers-color-scheme: dark) {\n"
        "  :root {\n"
        "    --bg: #131317;\n"
        "    --surface: #18181d;\n"
        "    --fg: #e4e4e7;\n"
        "    --muted: #8e8e98;\n"
        "    --border: #26262f;\n"
        "    --accent: #d4d4d8;\n"
        "    --code-bg: #1f1f26;\n"
        "  }\n"
        "}\n"
        "* { box-sizing: border-box; }\n"
        "html { scroll-behavior: smooth; }\n"
        "body {\n"
        "  margin: 0;\n"
        "  background: var(--bg);\n"
        "  color: var(--fg);\n"
        "  font-family: \"Songti SC\", \"Source Han Serif SC\", \"Noto Serif CJK SC\", "
        "\"SimSun\", Georgia, serif;\n"
        f"  font-size: {font_px}px;\n"
        f"  line-height: {line_height:.2f};\n"
        "}\n"
        ".reader-layout {\n"
        "  max-width: 1120px;\n"
        "  margin: 0 auto;\n"
        "  padding: 24px 20px 64px;\n"
        "  display: grid;\n"
        "  grid-template-columns: 260px minmax(0, 1fr);\n"
        "  gap: 28px;\n"
        "  align-items: start;\n"
        "}\n"
        "@media (max-width: 860px) {\n"
        "  .reader-layout {\n"
        "    grid-template-columns: minmax(0, 1fr);\n"
        "  }\n"
        "  .toc-sidebar {\n"
        "    position: static !important;\n"
        "    max-height: none !important;\n"
        "  }\n"
        "}\n"
        ".toc-sidebar {\n"
        "  position: sticky;\n"
        "  top: 20px;\n"
        "  max-height: calc(100vh - 40px);\n"
        "  overflow-y: auto;\n"
        "  background: var(--surface);\n"
        "  border: 1px solid var(--border);\n"
        "  border-radius: 10px;\n"
        "  padding: 14px 16px;\n"
        "  font-family: \"PingFang SC\", \"Microsoft YaHei\", sans-serif;\n"
        "  font-size: 14px;\n"
        "}\n"
        ".toc-sidebar summary {\n"
        "  cursor: pointer;\n"
        "  font-weight: 600;\n"
        "  color: var(--accent);\n"
        "  user-select: none;\n"
        "}\n"
        ".toc-sidebar ol {\n"
        "  margin: 12px 0 0;\n"
        "  padding-left: 18px;\n"
        "}\n"
        ".toc-sidebar li {\n"
        "  margin: 6px 0;\n"
        "  line-height: 1.4;\n"
        "}\n"
        ".toc-sidebar a {\n"
        "  color: var(--fg);\n"
        "  text-decoration: none;\n"
        "}\n"
        ".toc-sidebar a:hover {\n"
        "  text-decoration: underline;\n"
        "}\n"
        "main.book-main {\n"
        "  background: var(--surface);\n"
        "  border: 1px solid var(--border);\n"
        "  border-radius: 12px;\n"
        "  padding: 36px 42px;\n"
        "}\n"
        "@media (max-width: 640px) {\n"
        "  main.book-main { padding: 22px 18px; }\n"
        "}\n"
        "header.book-header {\n"
        "  border-bottom: 1px solid var(--border);\n"
        "  padding-bottom: 24px;\n"
        "  margin-bottom: 32px;\n"
        "  text-align: center;\n"
        "}\n"
        ".cover-img {\n"
        "  max-width: 220px;\n"
        "  max-height: 320px;\n"
        "  border-radius: 8px;\n"
        "  border: 1px solid var(--border);\n"
        "  margin-bottom: 16px;\n"
        "}\n"
        ".book-title {\n"
        "  margin: 0 0 8px;\n"
        "  font-size: 1.75em;\n"
        "  font-family: \"PingFang SC\", \"Microsoft YaHei\", sans-serif;\n"
        "}\n"
        ".book-meta {\n"
        "  color: var(--muted);\n"
        "  font-size: 0.9em;\n"
        "  font-family: \"PingFang SC\", \"Microsoft YaHei\", sans-serif;\n"
        "}\n"
        ".book-desc {\n"
        "  margin-top: 16px;\n"
        "  text-align: left;\n"
        "  color: var(--muted);\n"
        "  font-size: 0.92em;\n"
        "}\n"
        "section.chapter {\n"
        "  padding-top: 12px;\n"
        "  margin-bottom: 44px;\n"
        "  border-bottom: 1px solid var(--border);\n"
        "  padding-bottom: 32px;\n"
        "}\n"
        "section.chapter:last-child {\n"
        "  border-bottom: none;\n"
        "  margin-bottom: 0;\n"
        "}\n"
        "section.chapter h1 {\n"
        "  font-family: \"PingFang SC\", \"Microsoft YaHei\", sans-serif;\n"
        "  font-size: 1.38em;\n"
        "  margin: 0 0 0.9em;\n"
        "  color: var(--accent);\n"
        "}\n"
        "section.chapter p {\n"
        f"  text-indent: {indent_em};\n"
        "  margin: 0.55em 0;\n"
        "  text-align: justify;\n"
        "}\n"
        "blockquote {\n"
        "  margin: 0.9em 0 0.9em 1em;\n"
        "  padding: 0.4em 0.9em;\n"
        "  border-left: 3px solid var(--border);\n"
        "  color: var(--muted);\n"
        "}\n"
        "blockquote p { text-indent: 0 !important; }\n"
        "pre {\n"
        "  background: var(--code-bg);\n"
        "  padding: 12px 14px;\n"
        "  border-radius: 6px;\n"
        "  overflow-x: auto;\n"
        "  white-space: pre-wrap;\n"
        "  font-size: 0.88em;\n"
        "}\n"
        "figure {\n"
        "  margin: 1.2em 0;\n"
        "  text-align: center;\n"
        "}\n"
        "figure img {\n"
        "  max-width: 100%;\n"
        "  height: auto;\n"
        "  border-radius: 6px;\n"
        "}\n"
        "aside.annotations {\n"
        "  margin-top: 24px;\n"
        "  padding-top: 14px;\n"
        "  border-top: 1px dashed var(--border);\n"
        "}\n"
        "aside.annotations h2 {\n"
        "  font-size: 1.05em;\n"
        "  color: var(--muted);\n"
        "}\n"
        ".annotation-card {\n"
        "  margin: 10px 0;\n"
        "  padding: 10px 14px;\n"
        "  border-left: 3px solid #c9b99a;\n"
        "  background: var(--bg);\n"
        "  border-radius: 4px;\n"
        "}\n"
        ".annotation-card p { text-indent: 0 !important; margin: 4px 0; }\n"
    )


def export_html(
    doc: BookDocument,
    out_path: Path | str,
    *,
    options: ExportOptions | None = None,
    annotations: list[AnnotationItem] | None = None,
    progress_cb: Callable | None = None,
    cancel=None,
    protected_paths: Iterable[Path | str] | None = None,
) -> Path:
    """Export ``BookDocument`` to a self-contained offline single-file HTML5 reader."""
    _check_cancel(cancel)
    opts = options or ExportOptions(fmt="html")
    meta = doc.metadata
    lang = _clean_xml(meta.language or "zh").strip() or "zh"
    book_title = _clean_xml(meta.title or "").strip() or "未命名书籍"

    chapters = _effective_chapters(doc)
    ann_map = _group_chapter_annotations(chapters, annotations) if opts.include_annotations else {}
    _, img_lookup = _build_resource_catalog(doc)
    total_steps = len(chapters) + 1

    cover_tag = ""
    if opts.include_cover and meta.cover_bytes:
        cover_mime, _ = _detect_image_mime(meta.cover_bytes, meta.cover_mime)
        cover_b64 = base64.b64encode(meta.cover_bytes).decode("ascii")
        cover_tag = f'      <img class="cover-img" src="data:{cover_mime};base64,{cover_b64}" alt="封面"/>\n'

    meta_badges: list[str] = [_xml_esc(meta.authors_display)]
    cat_label = _category_display(meta.category)
    if cat_label:
        meta_badges.append(_xml_esc(cat_label))
    if meta.pub_year and _clean_xml(meta.pub_year).strip():
        meta_badges.append(_xml_esc(meta.pub_year.strip()))
    total_words = doc.total_words()
    if total_words > 0:
        meta_badges.append(f"{total_words} 字")

    desc_html = ""
    if meta.description and _clean_xml(meta.description).strip():
        desc_paras = [
            f"<p>{_xml_esc(_strip_leading_indent(line.strip()))}</p>"
            for line in _clean_xml(meta.description).splitlines()
            if _strip_leading_indent(line.strip())
        ]
        if desc_paras:
            desc_html = f'      <div class="book-desc">{"".join(desc_paras)}</div>\n'

    toc_items: list[str] = []
    chapter_sections: list[str] = []

    for pos, chapter in enumerate(chapters):
        _check_cancel(cancel)
        seq_num = pos + 1
        ch_id = f"ch-{seq_num}"
        heading = _display_chapter_title(seq_num, chapter.title)
        toc_items.append(f'          <li><a href="#{ch_id}">{_xml_esc(heading)}</a></li>\n')

        blocks = _extract_chapter_blocks(chapter, seq_num)
        sec: list[str] = [
            f'      <section id="{ch_id}" class="chapter">\n',
            f"        <h1>{_xml_esc(heading)}</h1>\n",
        ]
        wrote_any = False
        for blk in blocks:
            if blk.kind == "hr":
                sec.append("        <hr/>\n")
                wrote_any = True
            elif blk.kind == "image":
                pkg = _resolve_image_ref(blk.image_href, img_lookup)
                alt = _xml_esc(blk.alt or "插图")
                if pkg is not None:
                    sec.append(
                        f'        <figure><img src="{pkg.data_uri()}" alt="{alt}"/></figure>\n'
                    )
                    wrote_any = True
                elif blk.alt:
                    sec.append(f"        <p>[插图：{alt}]</p>\n")
                    wrote_any = True
            elif blk.kind == "code":
                sec.append(f"        <pre><code>{_xml_esc(blk.text)}</code></pre>\n")
                wrote_any = True
            elif blk.kind == "quote":
                sec.append(f"        <blockquote><p>{_render_spans_xhtml(blk)}</p></blockquote>\n")
                wrote_any = True
            elif blk.kind in ("h1", "h2", "h3"):
                tag = "h2" if blk.kind == "h1" else blk.kind
                sec.append(f"        <{tag}>{_render_spans_xhtml(blk)}</{tag}>\n")
                wrote_any = True
            else:
                # Strip external http(s) links in strict zero-external-URL HTML5 export
                safe_blk = (
                    _RenderBlock(
                        kind=blk.kind,
                        text=blk.text,
                        spans=tuple(
                            InlineSpan(
                                text=sp.text,
                                bold=sp.bold,
                                italic=sp.italic,
                                code=sp.code,
                                link_href=sp.link_href if sp.link_href.startswith("#") else "",
                            )
                            for sp in blk.spans
                        ),
                    )
                    if blk.spans
                    else blk
                )
                rendered = _render_spans_xhtml(safe_blk)
                if rendered:
                    sec.append(f"        <p>{rendered}</p>\n")
                    wrote_any = True

        if not wrote_any:
            sec.append("        <p>（本章暂无正文）</p>\n")

        chapter_anns = ann_map.get(pos, [])
        if chapter_anns:
            sec.append('        <aside class="annotations">\n')
            sec.append("          <h2>本章批注与高亮</h2>\n")
            for ann in chapter_anns:
                quote = _clean_xml(ann.quote_text or "").strip()
                note = _clean_xml(ann.note_text or "").strip()
                border_hex = ann.color_hex
                sec.append(
                    f'          <div class="annotation-card" style="border-left-color: {border_hex};">\n'
                )
                if quote:
                    sec.append(f"            <p>「{_xml_esc(quote)}」</p>\n")
                if note:
                    sec.append(f"            <p><strong>笔记：</strong>{_xml_esc(note)}</p>\n")
                sec.append("          </div>\n")
            sec.append("        </aside>\n")

        sec.append("      </section>\n")
        chapter_sections.append("".join(sec))
        _notify_progress(progress_cb, seq_num, total_steps, heading)

    toc_aside = ""
    layout_style = ""
    if opts.include_toc:
        toc_aside = (
            '    <aside class="toc-sidebar">\n'
            "      <details open>\n"
            f"        <summary>目录（共 {len(chapters)} 章）</summary>\n"
            "        <nav>\n"
            "          <ol>\n"
            f"{''.join(toc_items)}"
            "          </ol>\n"
            "        </nav>\n"
            "      </details>\n"
            "    </aside>\n"
        )
    else:
        layout_style = ' style="grid-template-columns: minmax(0, 1fr); max-width: 820px;"'

    html_doc = (
        "<!DOCTYPE html>\n"
        f'<html lang="{_xml_esc(lang)}">\n'
        "<head>\n"
        '  <meta charset="utf-8">\n'
        '  <meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f'  <meta name="author" content="{_xml_esc(meta.authors_display)}">\n'
        f"  <title>{_xml_esc(book_title)}</title>\n"
        "  <style>\n"
        f"{_build_html5_reader_css(opts)}"
        "  </style>\n"
        "</head>\n"
        "<body>\n"
        f'  <div class="reader-layout"{layout_style}>\n'
        f"{toc_aside}"
        '    <main class="book-main">\n'
        '      <header class="book-header">\n'
        f"{cover_tag}"
        f'        <h1 class="book-title">{_xml_esc(book_title)}</h1>\n'
        f'        <div class="book-meta">{" · ".join(meta_badges)}</div>\n'
        f"{desc_html}"
        "      </header>\n"
        f"{''.join(chapter_sections)}"
        "    </main>\n"
        "  </div>\n"
        "</body>\n"
        "</html>\n"
    )

    result = _atomic_write_bytes(
        out_path,
        html_doc.encode("utf-8"),
        cancel=cancel,
        validator=lambda tmp: _validate_html_temp_file(tmp, cancel=cancel),
        protected_paths=protected_paths,
    )
    _notify_progress(progress_cb, total_steps, total_steps, book_title)
    return result


# ---------------------------------------------------------------------------
# 5. FictionBook 2.0 XML (.fb2) Exporter
# ---------------------------------------------------------------------------

def _fb2_author_xml(raw_author: str) -> str:
    cleaned = _clean_xml(raw_author or "").strip() or "佚名"
    parts = cleaned.split(None, 1)
    if len(parts) == 2:
        return (
            "      <author>\n"
            f"        <first-name>{_xml_esc(parts[0])}</first-name>\n"
            f"        <last-name>{_xml_esc(parts[1])}</last-name>\n"
            "      </author>\n"
        )
    return (
        "      <author>\n"
        f"        <last-name>{_xml_esc(cleaned)}</last-name>\n"
        "      </author>\n"
    )


def export_fb2(
    doc: BookDocument,
    out_path: Path | str,
    *,
    options: ExportOptions | None = None,
    annotations: list[AnnotationItem] | None = None,
    progress_cb: Callable | None = None,
    cancel=None,
    protected_paths: Iterable[Path | str] | None = None,
) -> Path:
    """Export ``BookDocument`` to a valid FictionBook 2.0 XML (``.fb2``) file."""
    _check_cancel(cancel)
    opts = options or ExportOptions(fmt="fb2")
    meta = doc.metadata
    lang = _clean_xml(meta.language or "zh").strip() or "zh"
    book_title = _clean_xml(meta.title or "").strip() or "未命名书籍"
    genre = _clean_xml(meta.category or "literature").strip() or "literature"

    chapters = _effective_chapters(doc)
    ann_map = _group_chapter_annotations(chapters, annotations) if opts.include_annotations else {}
    packaged_imgs, img_lookup = _build_resource_catalog(doc)
    total_steps = len(chapters) + 1

    has_cover = bool(opts.include_cover and meta.cover_bytes)
    cover_bin_id = "cover.jpg"
    cover_mime = "image/jpeg"
    if has_cover:
        cover_mime, cover_ext = _detect_image_mime(meta.cover_bytes, meta.cover_mime)
        cover_bin_id = "cover.jpg" if cover_ext == ".jpg" else f"cover{cover_ext}"

    authors = meta.authors if meta.authors else ("佚名",)
    authors_xml = "".join(_fb2_author_xml(a) for a in authors)

    annotation_xml = ""
    if meta.description and _clean_xml(meta.description).strip():
        desc_ps = [
            f"        <p>{_xml_esc(_strip_leading_indent(line.strip()))}</p>\n"
            for line in _clean_xml(meta.description).splitlines()
            if _strip_leading_indent(line.strip())
        ]
        if desc_ps:
            annotation_xml = f"      <annotation>\n{''.join(desc_ps)}      </annotation>\n"

    date_xml = ""
    if meta.pub_year and _clean_xml(meta.pub_year).strip():
        yr = _xml_esc(meta.pub_year.strip())
        date_xml = f'      <date value="{yr}">{yr}</date>\n'

    coverpage_xml = ""
    if has_cover:
        coverpage_xml = f'      <coverpage><image l:href="#{_xml_esc(cover_bin_id)}"/></coverpage>\n'

    publish_fields: list[str] = [f"      <book-name>{_xml_esc(book_title)}</book-name>\n"]
    if meta.publisher and _clean_xml(meta.publisher).strip():
        publish_fields.append(f"      <publisher>{_xml_esc(meta.publisher.strip())}</publisher>\n")
    if meta.pub_year and _clean_xml(meta.pub_year).strip():
        publish_fields.append(f"      <year>{_xml_esc(meta.pub_year.strip())}</year>\n")
    if meta.isbn and _clean_xml(meta.isbn).strip():
        publish_fields.append(f"      <isbn>{_xml_esc(meta.isbn.strip())}</isbn>\n")

    sections_xml: list[str] = []
    for pos, chapter in enumerate(chapters):
        _check_cancel(cancel)
        seq_num = pos + 1
        heading = _display_chapter_title(seq_num, chapter.title)
        blocks = _extract_chapter_blocks(chapter, seq_num)

        sec: list[str] = [
            f'    <section id="ch_{seq_num:04d}">\n',
            f"      <title><p>{_xml_esc(heading)}</p></title>\n",
        ]
        wrote_any = False
        for blk in blocks:
            if blk.kind == "hr":
                sec.append("      <empty-line/>\n")
                wrote_any = True
            elif blk.kind == "image":
                pkg = _resolve_image_ref(blk.image_href, img_lookup)
                if pkg is not None:
                    sec.append(f'      <image l:href="#{_xml_esc(pkg.fb2_id)}"/>\n')
                    wrote_any = True
                elif blk.alt:
                    sec.append(f"      <p>[插图：{_xml_esc(blk.alt)}]</p>\n")
                    wrote_any = True
            elif blk.kind == "code":
                for line in _clean_xml(blk.text).splitlines():
                    sec.append(f"      <p><code>{_xml_esc(line)}</code></p>\n")
                wrote_any = True
            elif blk.kind == "quote":
                sec.append(f"      <cite><p>{_render_spans_fb2(blk)}</p></cite>\n")
                wrote_any = True
            elif blk.kind in ("h1", "h2", "h3"):
                sec.append(f"      <subtitle>{_render_spans_fb2(blk)}</subtitle>\n")
                wrote_any = True
            else:
                rendered = _render_spans_fb2(blk)
                if rendered:
                    sec.append(f"      <p>{rendered}</p>\n")
                    wrote_any = True

        if not wrote_any:
            sec.append("      <p>（本章暂无正文）</p>\n")

        chapter_anns = ann_map.get(pos, [])
        if chapter_anns:
            sec.append("      <empty-line/>\n")
            sec.append("      <subtitle>本章批注与高亮</subtitle>\n")
            for ann in chapter_anns:
                quote = _clean_xml(ann.quote_text or "").strip()
                note = _clean_xml(ann.note_text or "").strip()
                sec.append("      <cite>\n")
                if quote:
                    sec.append(f"        <p>「{_xml_esc(quote)}」</p>\n")
                if note:
                    sec.append(f"        <p><strong>笔记：</strong>{_xml_esc(note)}</p>\n")
                sec.append("      </cite>\n")

        sec.append("    </section>\n")
        sections_xml.append("".join(sec))
        _notify_progress(progress_cb, seq_num, total_steps, heading)

    binaries_xml: list[str] = []
    if has_cover:
        b64_cover = base64.b64encode(meta.cover_bytes).decode("ascii")
        binaries_xml.append(
            f'  <binary id="{_xml_esc(cover_bin_id)}" content-type="{_xml_esc(cover_mime)}">'
            f"{b64_cover}</binary>\n"
        )
    for pkg_img in packaged_imgs:
        b64_img = base64.b64encode(pkg_img.data).decode("ascii")
        binaries_xml.append(
            f'  <binary id="{_xml_esc(pkg_img.fb2_id)}" content-type="{_xml_esc(pkg_img.mime_type)}">'
            f"{b64_img}</binary>\n"
        )

    fb2_raw = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<FictionBook xmlns="http://www.gribuser.ru/xml/fictionbook/2.0" '
        'xmlns:l="http://www.w3.org/1999/xlink">\n'
        "  <description>\n"
        "    <title-info>\n"
        f"      <genre>{_xml_esc(genre)}</genre>\n"
        f"{authors_xml}"
        f"      <book-title>{_xml_esc(book_title)}</book-title>\n"
        f"{annotation_xml}"
        f"{date_xml}"
        f"{coverpage_xml}"
        f"      <lang>{_xml_esc(lang)}</lang>\n"
        "    </title-info>\n"
        "    <document-info>\n"
        f"      <id>{_xml_esc(meta.stable_book_id())}</id>\n"
        "      <version>1.0</version>\n"
        "    </document-info>\n"
        "    <publish-info>\n"
        f"{''.join(publish_fields)}"
        "    </publish-info>\n"
        "  </description>\n"
        "  <body>\n"
        f"{''.join(sections_xml)}"
        "  </body>\n"
        f"{''.join(binaries_xml)}"
        "</FictionBook>\n"
    ).encode("utf-8")

    _assert_strict_xml(fb2_raw, "FictionBook 2.0")
    result = _atomic_write_bytes(
        out_path,
        fb2_raw,
        cancel=cancel,
        validator=lambda tmp: _validate_fb2_temp_file(tmp, cancel=cancel),
        protected_paths=protected_paths,
    )
    _notify_progress(progress_cb, total_steps, total_steps, book_title)
    return result


# ---------------------------------------------------------------------------
# 6. Unified 8-Format Dispatcher
# ---------------------------------------------------------------------------

def _call_delegate_exporter(
    fn: Callable,
    doc: BookDocument,
    out_path: Path | str,
    *,
    validate_fmt: str,
    options: ExportOptions | None,
    annotations: list[AnnotationItem] | None,
    progress_cb: Callable | None,
    cancel,
    protected_paths: Iterable[Path | str] | None = None,
) -> Path:
    sig = inspect.signature(fn)
    params = sig.parameters
    accepts_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    kwargs: dict[str, object] = {}
    if accepts_varkw or "options" in params:
        kwargs["options"] = options
    if accepts_varkw or "annotations" in params:
        kwargs["annotations"] = annotations
    if accepts_varkw or "progress_cb" in params:
        kwargs["progress_cb"] = progress_cb
    if accepts_varkw or "cancel" in params:
        kwargs["cancel"] = cancel
    with _owned_sibling_temp(out_path) as handle:
        _check_cancel(cancel)
        fn(doc, handle.path, **kwargs)
        handle.refresh_identity()
        _check_cancel(cancel)
        validate_ebook_file(handle.path, validate_fmt, cancel=cancel)
        return _publish_owned_temp(handle, protected_paths=protected_paths, cancel=cancel)


def export_book(
    doc: BookDocument,
    out_path: Path | str,
    *,
    options: ExportOptions | None = None,
    annotations: list[AnnotationItem] | None = None,
    progress_cb: Callable | None = None,
    cancel=None,
    protected_paths: Iterable[Path | str] | None = None,
) -> Path:
    """Dispatch book export across all 8 supported formats."""
    _check_cancel(cancel)
    raw_fmt = options.fmt if (options is not None and options.fmt) else Path(os.fspath(out_path)).suffix
    fmt = raw_fmt.strip().lower().lstrip(".")

    if fmt == "txt":
        return export_txt(
            doc,
            out_path,
            options=options,
            annotations=annotations,
            progress_cb=progress_cb,
            cancel=cancel,
            protected_paths=protected_paths,
        )
    if fmt == "epub":
        return export_epub(
            doc,
            out_path,
            options=options,
            annotations=annotations,
            progress_cb=progress_cb,
            cancel=cancel,
            protected_paths=protected_paths,
        )
    if fmt in ("md", "markdown"):
        return export_markdown(
            doc,
            out_path,
            options=options,
            annotations=annotations,
            progress_cb=progress_cb,
            cancel=cancel,
            protected_paths=protected_paths,
        )
    if fmt in ("html", "htm"):
        return export_html(
            doc,
            out_path,
            options=options,
            annotations=annotations,
            progress_cb=progress_cb,
            cancel=cancel,
            protected_paths=protected_paths,
        )
    if fmt == "fb2":
        return export_fb2(
            doc,
            out_path,
            options=options,
            annotations=annotations,
            progress_cb=progress_cb,
            cancel=cancel,
            protected_paths=protected_paths,
        )
    if fmt == "mobi":
        from .ebook_mobi import export_mobi

        return _call_delegate_exporter(
            export_mobi,
            doc,
            out_path,
            validate_fmt="mobi",
            options=options,
            annotations=annotations,
            progress_cb=progress_cb,
            cancel=cancel,
            protected_paths=protected_paths,
        )
    if fmt == "azw3":
        from .ebook_mobi import export_azw3

        return _call_delegate_exporter(
            export_azw3,
            doc,
            out_path,
            validate_fmt="azw3",
            options=options,
            annotations=annotations,
            progress_cb=progress_cb,
            cancel=cancel,
            protected_paths=protected_paths,
        )
    if fmt == "pdf":
        from .ebook_pdf_exporter import export_pdf

        return _call_delegate_exporter(
            export_pdf,
            doc,
            out_path,
            validate_fmt="pdf",
            options=options,
            annotations=annotations,
            progress_cb=progress_cb,
            cancel=cancel,
            protected_paths=protected_paths,
        )
    raise ValueError(f"不支持的电子书导出格式：{fmt!r}")


# ---------------------------------------------------------------------------
# 7. Reading Notes & Highlights Exporter
# ---------------------------------------------------------------------------

def _group_annotations_standalone(
    annotations: list[AnnotationItem],
) -> list[tuple[int, str, list[AnnotationItem]]]:
    by_chapter: dict[int, list[AnnotationItem]] = {}
    titles: dict[int, str] = {}
    sorted_anns = sorted(
        annotations,
        key=lambda a: (a.chapter_index, a.page_index, a.start_offset, a.created_at),
    )
    for item in sorted_anns:
        if not (item.quote_text or item.note_text):
            continue
        by_chapter.setdefault(item.chapter_index, []).append(item)
        if item.chapter_title and item.chapter_index not in titles:
            titles[item.chapter_index] = item.chapter_title.strip()
    groups: list[tuple[int, str, list[AnnotationItem]]] = []
    for ch_idx in sorted(by_chapter):
        raw_title = titles.get(ch_idx, "")
        heading = raw_title if raw_title else f"第{max(1, ch_idx + 1)}章"
        groups.append((ch_idx, heading, by_chapter[ch_idx]))
    return groups


def _format_annotation_timestamp(ts: float) -> str:
    if ts <= 0:
        return ""
    try:
        return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M")
    except (OSError, OverflowError, ValueError):
        return ""


def export_annotations(
    meta: BookMetadata,
    annotations: list[AnnotationItem],
    out_path: Path | str,
    *,
    fmt: str = "md",
    options: ExportOptions | None = None,
    cancel=None,
    protected_paths: Iterable[Path | str] | None = None,
) -> Path:
    """Export reading highlights and notes grouped by chapter to ``md``, ``txt``, or ``pdf``."""
    _check_cancel(cancel)
    raw_fmt = fmt or (options.fmt if options else "") or Path(os.fspath(out_path)).suffix
    norm_fmt = raw_fmt.strip().lower().lstrip(".") or "md"

    if norm_fmt == "pdf":
        from .ebook_pdf_exporter import export_annotations_pdf

        with _owned_sibling_temp(out_path) as handle:
            _check_cancel(cancel)
            export_annotations_pdf(meta, annotations, handle.path, options=options)
            handle.refresh_identity()
            _check_cancel(cancel)
            validate_ebook_file(handle.path, "pdf", cancel=cancel)
            return _publish_owned_temp(handle, protected_paths=protected_paths, cancel=cancel)

    opts = options or ExportOptions(fmt=norm_fmt)
    nl = _resolve_line_ending(opts.line_ending)
    book_title = _clean_txt(meta.title or "").strip() or "未命名书籍"
    groups = _group_annotations_standalone(annotations or [])
    total_count = sum(len(items) for _, _, items in groups)

    if norm_fmt in ("md", "markdown"):
        authors = meta.authors if meta.authors else ("佚名",)
        lines: list[str] = [
            "---",
            f"title: {_yaml_quote(book_title + ' · 读书笔记')}",
            "authors:",
        ]
        for author in authors:
            lines.append(f"  - {_yaml_quote(author)}")
        lines.extend([
            f"highlights_count: {total_count}",
            "---",
            "",
            f"# 《{_clean_xml(book_title)}》高亮与读书笔记",
            "",
            f"- **作者**：{_clean_xml(meta.authors_display)}",
            f"- **记录条数**：{total_count}",
            "",
        ])
        if not groups:
            lines.append("*（暂无高亮与读书笔记）*")
        else:
            for _, ch_heading, items in groups:
                lines.extend(["---", "", f"## {_clean_xml(ch_heading)}", ""])
                for item in items:
                    quote = _clean_xml(item.quote_text or "").strip()
                    note = _clean_xml(item.note_text or "").strip()
                    color_label = _COLOR_LABELS.get(item.color_key, "暖沙")
                    badges = [color_label]
                    if item.page_index > 0:
                        badges.append(f"第 {item.page_index + 1} 页")
                    stamp = _format_annotation_timestamp(item.updated_at or item.created_at)
                    if stamp:
                        badges.append(stamp)
                    badge_str = " · ".join(badges)
                    if quote:
                        lines.append(f"> 「{quote}」")
                        lines.append(f"> *({badge_str})*")
                    if note:
                        if quote:
                            lines.append("")
                        lines.append(f"**笔记**：{note}" if quote else f"- **笔记** *({badge_str})*：{note}")
                    lines.append("")
        payload = _normalize_newlines("\n".join(lines).rstrip() + "\n", nl).encode("utf-8")
        return _atomic_write_bytes(
            out_path,
            payload,
            cancel=cancel,
            validator=lambda tmp: _validate_text_temp_file(tmp, min_bytes=8, cancel=cancel),
            protected_paths=protected_paths,
        )

    if norm_fmt == "txt":
        encoding = _resolve_txt_encoding(opts.txt_encoding)
        indent = "\u3000\u3000" if opts.indent_paragraphs else ""
        txt_lines: list[str] = [
            f"《{book_title}》高亮与读书笔记",
            f"作者：{_clean_txt(meta.authors_display)}",
            f"记录条数：{total_count}",
            "=" * 36,
        ]
        if not groups:
            txt_lines.extend(["", f"{indent}（暂无高亮与读书笔记）"])
        else:
            for _, ch_heading, items in groups:
                txt_lines.extend(["", f"【{_clean_txt(ch_heading)}】"])
                for idx, item in enumerate(items, start=1):
                    quote = _clean_txt(item.quote_text or "").strip()
                    note = _clean_txt(item.note_text or "").strip()
                    color_label = _COLOR_LABELS.get(item.color_key, "暖沙")
                    meta_tag = f"[{color_label}]"
                    if item.page_index > 0:
                        meta_tag += f"[第{item.page_index + 1}页]"
                    if quote:
                        txt_lines.append(f"{indent}{idx}. {meta_tag} 「{quote}」")
                    if note:
                        prefix = f"{indent}   " if quote else f"{indent}{idx}. {meta_tag} "
                        txt_lines.append(f"{prefix}笔记：{note}")
        txt_lines.append("")
        full_txt = _normalize_newlines("\n".join(txt_lines), nl)
        payload = full_txt.encode(encoding, errors="replace")

        def _validate_notes_txt(tmp: Path) -> None:
            validate_ebook_file(tmp, "txt", cancel=cancel)

        return _atomic_write_bytes(
            out_path,
            payload,
            cancel=cancel,
            validator=_validate_notes_txt,
            protected_paths=protected_paths,
        )

    raise ValueError(f"不支持的读书笔记导出格式：{norm_fmt!r}")


__all__ = [
    "export_annotations",
    "export_book",
    "export_epub",
    "export_fb2",
    "export_html",
    "export_markdown",
    "export_txt",
    "plan_nonconflicting_output_path",
]
