"""OpenStax's public publisher catalogue and advertised complete PDF files.

Only explicit search/detail calls access the network. Catalogue filtering is
local to the publisher's complete book index, never a fabricated full-web
search. A fresh detail response decides access and files; neither a catalogue
entry nor a successful HTML response is download authorization.
"""
from __future__ import annotations

import hashlib
from html import unescape
from html.parser import HTMLParser
import json
import math
import re
from threading import RLock
import time
from urllib.parse import urlsplit

from .aggregation_http import fetch_document
from .aggregation_models import CatalogItem, DownloadOption, ProviderInfo, SearchPage
from .media_transport import MediaCancelled

ORIGIN = "https://openstax.org"
CATALOG_URL = ORIGIN + "/apps/cms/api/books/?format=json"
MAX_BODY = 4 * 1024 * 1024
MAX_CATALOG = 512
_ID = re.compile(r"[1-9][0-9]{0,9}\Z")
_SLUG = re.compile(r"books/[a-z0-9]+(?:-[a-z0-9]+)*\Z")
_DOWNLOAD_HOSTS = frozenset(("assets.openstax.org", "d3bxy9euw4e147.cloudfront.net"))


class _Plain(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)


def _text(value, maximum=1024):
    if not isinstance(value, str):
        return ""
    parser = _Plain()
    parser.feed(value[:maximum * 4])
    return " ".join(unescape(" ".join(parser.parts)).replace("\x00", "").split())[:maximum]


def _url(value, *, metadata=False):
    if (not isinstance(value, str) or not value or len(value) > 8192
            or any(ord(char) < 33 or ord(char) == 127 for char in value) or "\\" in value):
        return ""
    try:
        parts = urlsplit(value)
        hosts = frozenset(("openstax.org", "www.openstax.org")) if metadata else _DOWNLOAD_HOSTS
        if (parts.scheme != "https" or parts.hostname not in hosts or parts.port not in (None, 443)
                or parts.username is not None or parts.password is not None or parts.fragment):
            return ""
    except ValueError:
        return ""
    return value


def _query(value):
    if (not isinstance(value, str) or len(value.encode("utf-8")) > 1024
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise ValueError("搜索词必须是有界文本")
    return " ".join(value.split())


def _deadline(timeout):
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 300:
        raise ValueError("查询时限无效")
    return time.monotonic() + timeout


def _check(cancel, deadline):
    if cancel is not None and cancel():
        raise MediaCancelled("电子书查询已取消")
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("OpenStax 查询超时")
    return remaining


def _json(raw):
    if not isinstance(raw, bytes) or len(raw) > MAX_BODY:
        raise ValueError("OpenStax 元数据超过上限")
    try:
        value = json.loads(raw.decode("utf-8-sig"))
    except (ValueError, UnicodeError, RecursionError):
        raise ValueError("OpenStax 返回的不是有效 JSON") from None
    if not isinstance(value, dict):
        raise ValueError("OpenStax 元数据结构无效")
    return value


class OpenStaxBooksProvider:
    """Search live OpenStax titles/subjects; resolve publisher PDF editions."""

    def __init__(self, fetch=None, *, provider_id="openstax_books", name="OpenStax 开放教材",
                 cache_seconds=900):
        if type(cache_seconds) not in (int, float) or not math.isfinite(cache_seconds) or not 0 <= cache_seconds <= 86400:
            raise ValueError("目录缓存时长无效")
        self.info = ProviderInfo(provider_id, name, "ebooks", homepage=ORIGIN,
            description="无需账号的开放教材 PDF；按出版社实际目录的书名和学科检索，需登录条目另行标明。")
        self._fetch = fetch or fetch_document
        self._cache_seconds = cache_seconds
        self._lock = RLock()
        self._catalog = None
        self._catalog_at = 0.0
        self._search_details = {}

    def _document(self, url, cancel, deadline, proxy):
        if not _url(url, metadata=True):
            raise ValueError("OpenStax 元数据地址无效")
        remaining = _check(cancel, deadline)
        response = self._fetch(url, cancel=cancel, timeout=remaining, max_bytes=MAX_BODY,
                               proxy=proxy, referer=ORIGIN)
        _check(cancel, deadline)
        if (not _url(response.url, metadata=True) or getattr(response, "body_truncated", False)
                or response.content_type.partition(";")[0].strip().lower() not in ("application/json", "application/vnd.api+json")):
            raise ValueError("OpenStax 返回了非目录响应")
        return _json(response.body)

    def _index(self, cancel, deadline, proxy):
        _check(cancel, deadline)
        with self._lock:
            if self._catalog is not None and time.monotonic() - self._catalog_at < self._cache_seconds:
                return self._catalog
        value = self._document(CATALOG_URL, cancel, deadline, proxy)
        books = value.get("books")
        meta = value.get("meta")
        if (not isinstance(meta, dict) or meta.get("type") != "books.BookIndex"
                or not isinstance(books, list) or len(books) > MAX_CATALOG):
            raise ValueError("OpenStax 目录结构或条目数量无效")
        items = []
        seen = set()
        for row in books:
            _check(cancel, deadline)
            if not isinstance(row, dict) or row.get("book_state") != "live":
                continue
            identifier = str(row.get("id")) if type(row.get("id")) is int else ""
            slug, title = row.get("slug"), _text(row.get("title"))
            if not _ID.fullmatch(identifier) or not isinstance(slug, str) or not _SLUG.fullmatch(slug) or not title:
                continue
            if identifier in seen:
                continue
            seen.add(identifier)
            subjects = tuple(_text(item, 128) for field in ("subjects", "subject_categories")
                for item in (row.get(field) if isinstance(row.get(field), list) else [])[:32] if _text(item, 128))
            files = any(_url(row.get(key)) for key in ("pdf_url", "high_resolution_pdf_url"))
            item = CatalogItem(self.info.id, identifier, "ebooks", title, source_url=ORIGIN + "/details/" + slug,
                description=" / ".join(dict.fromkeys(subjects)), formats=("PDF",) if files else (),
                evidence=("OpenStax publisher catalogue; file access requires fresh detail",))
            items.append(item)
        result = tuple(items)
        with self._lock:
            _check(cancel, deadline)
            self._catalog, self._catalog_at = result, time.monotonic()
        return result

    def search(self, query, *, cursor="", limit=25, cancel=None, timeout=25, proxy=None):
        query = _query(query)
        if type(limit) is not int or not 1 <= limit <= 50 or not isinstance(cursor, str):
            raise ValueError("每页数量或分页标记无效")
        signature = hashlib.sha256((query.casefold() + "\0" + str(limit)).encode()).hexdigest()[:24]
        offset = 0
        if cursor:
            prefix = "openstax1:" + signature + ":"
            tail = cursor.removeprefix(prefix)
            if not cursor.startswith(prefix) or not re.fullmatch(r"[0-9]{1,5}", tail):
                raise ValueError("分页标记与本次查询不一致")
            offset = int(tail)
        deadline = _deadline(timeout)
        catalog = self._index(cancel, deadline, proxy)
        tokens = query.casefold().split()
        with self._lock:
            extras = dict(self._search_details)
        matched = tuple(item for item in catalog if all(token in (item.title + " " + item.description + " " + extras.get(item.item_id, "")).casefold() for token in tokens))
        _check(cancel, deadline)
        selected = matched[offset:offset + limit]
        next_cursor = "openstax1:" + signature + ":" + str(offset + limit) if offset + limit < len(matched) else ""
        return SearchPage(self.info.id, selected, next_cursor=next_cursor,
            warnings=("在 OpenStax 出版社实际公开目录内筛选；不代表其他网站或全网书库。",))

    def detail(self, item, *, cancel=None, timeout=25, proxy=None):
        if (not isinstance(item, CatalogItem) or item.provider_id != self.info.id or item.kind != "ebooks"
                or item.redacted or not _ID.fullmatch(item.item_id)):
            raise ValueError("OpenStax 条目身份无效")
        deadline = _deadline(timeout)
        value = self._document(ORIGIN + "/apps/cms/api/v2/pages/" + item.item_id + "/", cancel, deadline, proxy)
        meta = value.get("meta")
        if type(value.get("id")) is not int or str(value["id"]) != item.item_id or not isinstance(meta, dict) or meta.get("type") != "books.Book":
            raise ValueError("OpenStax 详情与所选图书不一致")
        source_url = _url(meta.get("html_url"), metadata=True)
        if not source_url:
            raise ValueError("OpenStax 详情缺少有效来源页面")
        license_url = value.get("license_url") if isinstance(value.get("license_url"), str) else ""
        license_text = " · ".join(filter(None, (_text(value.get("license_name"), 512), license_url[:1024])))
        authors = tuple(_text(row.get("value", {}).get("name"), 256) for row in value.get("authors", [])[:64]
            if isinstance(row, dict) and isinstance(row.get("value"), dict)) if isinstance(value.get("authors"), list) else ()
        with self._lock:
            self._search_details[item.item_id] = " ".join((*authors, _text(value.get("digital_isbn_13"), 64), _text(value.get("print_isbn_13"), 64)))
            if len(self._search_details) > MAX_CATALOG:
                self._search_details.pop(next(iter(self._search_details)))
        needs_auth = value.get("requires_login") is True or bool(_text(value.get("require_login_message_text"), 1024))
        state = value.get("book_state")
        availability = "needs_auth" if needs_auth else "public" if state == "live" else "unavailable"
        note = "来源要求登录；不会把登录页面当作 PDF 文件" if needs_auth else "出版社提供的完整 PDF；保存前仍需核实实际响应和文件结构" if state == "live" else "此版本已退役或尚未公开提供"
        if any(authors):
            note += "；作者：" + " / ".join(name for name in authors if name)[:512]
        options, seen = [], set()
        for key, title in (("pdf_url", "标准 PDF"), ("high_resolution_pdf_url", "高清 PDF")):
            url = _url(value.get(key))
            if not url or url in seen:
                continue
            seen.add(url)
            options.append(DownloadOption(self.info.id, item.item_id, key, title=title,
                url=url if availability == "public" else "", format="pdf", mime="application/pdf",
                availability=availability, source_url=source_url, license=license_text,
                evidence=("OpenStax fresh book detail advertises this PDF",), note=note))
        _check(cancel, deadline)
        if not options:
            options.append(DownloadOption(self.info.id, item.item_id, "no-file", title=_text(value.get("title")) or item.title,
                availability=availability if availability != "public" else "unavailable", source_url=source_url,
                license=license_text, note="该书当前没有可匿名保存的 PDF 文件"))
        return tuple(options)


__all__ = ["OpenStaxBooksProvider"]
