"""Bounded, explicit public website metadata search for Standard Ebooks.

This is the public HTML catalogue, not the authenticated OPDS catalogue. Only a
requested page and a selected book's metadata are read; embedded resources,
scripts, chapter text and download payloads are never fetched here. Constructors
do no I/O. Pending cursors retain only the current result DTOs in bounded memory.
"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
import hashlib
from html.parser import HTMLParser
import math
import re
import secrets
from threading import RLock
import time
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit

from .aggregation_http import fetch_document
from .aggregation_models import CatalogItem, DownloadOption, ProviderInfo, SearchPage
from .media_transport import MediaCancelled

ORIGIN = "https://standardebooks.org"
PROVIDER = "standard_ebooks"
MAX_BODY = 4 * 1024 * 1024
MAX_NODES = 12000
MAX_DEPTH = 64
MAX_CARDS = 100
MAX_CURSORS = 8
CURSOR_TTL = 300
_VOID = frozenset(("area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"))
_SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*\Z", re.ASCII)
_TOKEN = re.compile(r"se_[0-9a-f]{32}\Z", re.ASCII)
_MIMES = {
    "epub": frozenset(("application/epub+zip", "application/kepub+zip")),
    "pdf": frozenset(("application/pdf",)),
    "kepub.epub": frozenset(("application/kepub+zip", "application/epub+zip")),
    "azw3": frozenset(("application/x-mobipocket-ebook", "application/vnd.amazon.ebook")),
    "mobi": frozenset(("application/x-mobipocket-ebook",)),
    "txt": frozenset(("text/plain",)),
    "acsm": frozenset(("application/vnd.adobe.adept+xml",)),
    "lcpl": frozenset(("application/vnd.readium.lcp.license.v1.0+json",)),
}


def _check(cancel, deadline):
    if cancel is not None and cancel():
        raise MediaCancelled("电子书查询已取消")
    if time.monotonic() >= deadline:
        raise ValueError("电子书元数据操作超时")


def _deadline(timeout):
    if (type(timeout) not in (int, float) or not math.isfinite(timeout)
            or not 0 < timeout <= 120):
        raise ValueError("电子书超时范围无效")
    return time.monotonic() + timeout


def _text(value, maximum=2048):
    value = " ".join(value.split())
    return value.encode("utf-8")[:maximum].decode("utf-8", errors="ignore")


def _query(value):
    if not isinstance(value, str) or len(value.encode("utf-8")) > 1024:
        raise ValueError("电子书搜索词无效或过长")
    if any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError("电子书搜索词包含控制字符")
    return value.strip()


def _https(value):
    if (not isinstance(value, str) or not value or len(value.encode("utf-8")) > 8192
            or any(ord(c) <= 32 or ord(c) == 127 for c in value)):
        raise ValueError("Standard Ebooks 地址无效")
    try:
        p = urlsplit(value)
        valid = (p.scheme == "https" and p.hostname == "standardebooks.org"
                 and p.port in (None, 443) and p.username is None and p.password is None
                 and not p.fragment)
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("Standard Ebooks 仅接受原站 HTTPS 元数据")
    return p


def _search_url(value, query):
    p = _https(value)
    if p.path != "/ebooks":
        raise ValueError("公开书目翻页路径无效")
    try:
        pairs = parse_qsl(p.query, keep_blank_values=True, strict_parsing=True, max_num_fields=8)
    except ValueError:
        raise ValueError("公开书目翻页参数无效") from None
    params = dict(pairs)
    if (len(params) != len(pairs) or set(params) - {"query", "page"}
            or params.get("query", "") != query):
        raise ValueError("公开书目翻页与搜索词不一致")
    page = params.get("page", "1")
    if not re.fullmatch(r"[1-9][0-9]{0,5}", page, flags=re.ASCII):
        raise ValueError("公开书目页码无效")
    canonical = {"query": query} if query else {}
    if int(page) != 1:
        canonical["page"] = page
    return ORIGIN + "/ebooks" + ("?" + urlencode(canonical) if canonical else ""), int(page)


def _book_url(value):
    p = _https(value)
    parts = p.path.split("/")
    if (p.query or not p.path.startswith("/ebooks/") or not 4 <= len(parts) <= 10
            or any(not _SLUG.fullmatch(s) for s in parts[2:])
            or any(s in ("downloads", "text", "sessions", "honeypot") for s in parts[2:])):
        raise ValueError("Standard Ebooks 作品地址无效")
    result = ORIGIN + p.path
    if len(result.encode("utf-8")) > 1024:
        raise ValueError("Standard Ebooks 作品地址过长")
    return result


@dataclass
class _Node:
    tag: str
    attrs: dict = field(default_factory=dict)
    children: list = field(default_factory=list)

    def has(self, name, token):
        return token in self.attrs.get(name, "").split()

    def nodes(self):
        yield self
        for child in self.children:
            if (isinstance(child, _Node) and child.tag not in ("script", "style", "template", "noscript")
                    and "hidden" not in child.attrs and child.attrs.get("aria-hidden") != "true"):
                yield from child.nodes()

    def text(self):
        return " ".join(c.text() if isinstance(c, _Node) else c for c in self.children
                        if not isinstance(c, _Node) or (c.tag not in ("script", "style", "template", "noscript")
                                                       and "hidden" not in c.attrs and c.attrs.get("aria-hidden") != "true"))


class _HTML(HTMLParser):
    def __init__(self, cancel, deadline):
        super().__init__(convert_charrefs=True)
        self.root = _Node("document")
        self.stack = [self.root]
        self.count = 0
        self.cancel = cancel
        self.deadline = deadline

    def handle_decl(self, decl):
        if decl.strip().casefold() != "doctype html":
            raise ValueError("不接受外部声明或实体")

    def unknown_decl(self, data):
        raise ValueError("公开书目包含未知声明")

    def handle_pi(self, data):
        if not re.fullmatch(r'xml\s+version=[\'\"]1\.0[\'\"](?:\s+encoding=[\'\"]utf-8[\'\"])?\s*\??', data, flags=re.I):
            raise ValueError("公开书目包含未知处理指令")

    def handle_starttag(self, tag, attrs):
        _check(self.cancel, self.deadline)
        self.count += 1
        if (self.count > MAX_NODES or len(self.stack) > MAX_DEPTH or len(attrs) > 32
                or len(tag) > 128 or len({k for k, _ in attrs}) != len(attrs)
                or any(len(k) > 128 or (v is not None and len(v.encode("utf-8")) > 16384) for k, v in attrs)):
            raise ValueError("公开书目结构超出限制")
        node = _Node(tag, {k: v or "" for k, v in attrs})
        self.stack[-1].children.append(node)
        if tag not in _VOID:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in _VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if tag in _VOID:
            return
        if len(self.stack) < 2 or self.stack[-1].tag != tag:
            raise ValueError("公开书目标签未正确闭合")
        self.stack.pop()

    def handle_data(self, data):
        self.count += 1
        if self.count > MAX_NODES:
            raise ValueError("公开书目节点超出限制")
        self.stack[-1].children.append(data)


def _parse(body, cancel, deadline):
    try:
        text = body.decode("utf-8-sig", errors="strict")
    except UnicodeError:
        raise ValueError("公开书目编码无效") from None
    if "\x00" in text or any(ord(c) < 32 and c not in "\t\r\n" for c in text):
        raise ValueError("公开书目包含无效控制字符")
    parser = _HTML(cancel, deadline)
    for offset in range(0, len(text), 4096):
        _check(cancel, deadline)
        parser.feed(text[offset:offset + 4096])
    parser.close()
    _check(cancel, deadline)
    if len(parser.stack) != 1:
        raise ValueError("公开书目标签不完整")
    return parser.root


def _one(nodes, message):
    rows = list(nodes)
    if len(rows) != 1:
        raise ValueError(message)
    return rows[0]


def _meta(node, prop):
    return tuple(n.attrs.get("content", "") for n in node.nodes()
                 if n.tag == "meta" and n.has("property", prop))


def _cards(tree, url, query, cancel, deadline):
    main = _one((n for n in tree.nodes() if n.tag == "main"), "公开目录缺少主体")
    form = _one((n for n in main.nodes() if n.tag == "form" and n.has("rel", "search")), "公开目录搜索表单变动")
    if (form.attrs.get("method", "").upper() != "GET"
            or urljoin(url, form.attrs.get("action", "")) != ORIGIN + "/ebooks"):
        raise ValueError("公开目录搜索入口变动")
    field = _one((n for n in form.nodes() if n.tag == "input" and n.attrs.get("name") == "query"), "公开目录搜索字段变动")
    if field.attrs.get("value", "") != query:
        raise ValueError("公开目录响应搜索词不一致")
    lists = [n for n in main.nodes() if n.tag == "ol" and n.has("class", "ebooks-list")]
    all_cards = [n for n in main.nodes() if n.tag == "li" and n.has("typeof", "schema:Book")]
    next_links = [n for n in main.nodes() if n.tag == "a" and n.has("rel", "next")]
    empty_markers = [n for n in main.children if isinstance(n, _Node) and n.tag == "p"
                     and n.has("class", "no-results") and "hidden" not in n.attrs
                     and n.attrs.get("aria-hidden") != "true"]
    if empty_markers:
        # The public website's observed empty result is a paragraph, without a
        # results list. Bind that explicit state to the requested catalogue page
        # and never let an empty marker hide cards or a next-page link.
        empty_text = re.sub(r"\s+([.,;:!?])", r"\1", _text(empty_markers[0].text()))
        if (len(empty_markers) == 1 and not lists and not all_cards and not next_links
                and main.has("class", "ebooks") and main.has("typeof", "schema:SearchResultsPage")
                and main.attrs.get("about")
                and _search_url(urljoin(url, main.attrs["about"]), query)[0] == _search_url(url, query)[0]
                and empty_text == "No ebooks matched your filters. You can try different filters, or browse all of our ebooks."):
            return (), ""
        raise ValueError("公开目录空结果声明与页面结构不一致")
    if len(lists) != 1:
        raise ValueError("公开目录结果结构变动或缺失")
    cards = [n for n in lists[0].children if isinstance(n, _Node) and n.tag == "li" and n.has("typeof", "schema:Book")] if lists else []
    if len(all_cards) != len(cards) or len(cards) > MAX_CARDS:
        raise ValueError("公开目录结果超出限制或结构变动")
    rows, seen = [], set()
    for card in cards:
        _check(cancel, deadline)
        source = _book_url(urljoin(url, card.attrs.get("about", "")))
        title_links = [n for p in card.children if isinstance(p, _Node) and p.tag == "p" and not p.has("property", "schema:author")
                       for n in p.children if isinstance(n, _Node) and n.tag == "a" and n.has("property", "schema:url")]
        link = _one(title_links, "公开目录书名结构变动")
        if _book_url(urljoin(url, link.attrs.get("href", ""))) != source:
            raise ValueError("公开目录作品身份不一致")
        title = _text(link.text())
        if not title:
            raise ValueError("公开目录作品缺少书名")
        authors = tuple(dict.fromkeys(_text(p.text(), 512) for p in card.children if isinstance(p, _Node)
                                     and p.tag == "p" and p.has("property", "schema:author")))
        if len(authors) > 32:
            raise ValueError("公开目录作者超出限制")
        art = ""
        image = next((n for n in card.nodes() if n.tag == "img" and n.has("property", "schema:image")), None)
        if image is not None:
            candidate = urljoin(url, image.attrs.get("src", ""))
            try:
                p = _https(candidate)
                if p.path.startswith("/images/covers/"):
                    art = candidate
            except ValueError:
                pass
        if source not in seen:
            rows.append(CatalogItem(PROVIDER, source, "ebooks", title, creators=authors, source_url=source,
                                    artwork_url=art, evidence=("source:public-html-catalogue",)))
            seen.add(source)
    if len(next_links) > 1:
        raise ValueError("公开目录存在多个下一页")
    next_url = ""
    if next_links:
        next_url, page = _search_url(urljoin(url, next_links[0].attrs.get("href", "")), query)
        if page != _search_url(url, query)[1] + 1:
            raise ValueError("公开目录下一页未顺序递进")
    return tuple(rows), next_url


@dataclass(frozen=True)
class _Pending:
    query: str
    items: tuple
    next_url: str
    created: float


class StandardEbooksCatalog:
    """One explicit public website page per network action, without OPDS access."""
    def __init__(self, fetch=None):
        self._fetch = fetch if fetch is not None else fetch_document
        self._pending = OrderedDict()
        self._lock = RLock()
        self.info = ProviderInfo(PROVIDER, "Standard Ebooks", "ebooks", ORIGIN,
                                 "公开网站书目搜索；逐页读取元数据，完整 OPDS 仍需授权。")

    def _read(self, url, *, deadline, cancel, proxy):
        _https(url)
        _check(cancel, deadline)
        response = self._fetch(url, cancel=cancel, timeout=deadline - time.monotonic(), max_bytes=MAX_BODY, proxy=proxy)
        _check(cancel, deadline)
        if not isinstance(response.body, bytes) or len(response.body) > MAX_BODY:
            raise ValueError("公开书目元数据过大或无效")
        _https(response.url)
        mime = response.content_type.partition(";")[0].strip().lower()
        if mime not in ("text/html", "application/xhtml+xml"):
            raise ValueError("公开书目未返回 HTML 元数据")
        return response.url, _parse(response.body, cancel, deadline)

    def _render(self, query, items, next_url, limit, cancel, deadline):
        _check(cancel, deadline)
        token = ""
        if len(items) > limit or next_url:
            token = "se_" + secrets.token_hex(16)
            with self._lock:
                now = time.monotonic()
                for old in tuple(self._pending):
                    if now - self._pending[old].created >= CURSOR_TTL:
                        self._pending.pop(old)
                self._pending[token] = _Pending(query, items[limit:], next_url, now)
                while len(self._pending) > MAX_CURSORS:
                    self._pending.popitem(last=False)
        return SearchPage(PROVIDER, items[:limit], token,
                          ("公开网站书目搜索；完整 OPDS 需授权，格式与访问条件以所选书籍详情为准。",))

    def search(self, query, *, cursor="", limit=25, cancel=None, timeout=25, proxy=None):
        deadline = _deadline(timeout)
        _check(cancel, deadline)
        query = _query(query)
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError("每页数量须为1至50")
        if not isinstance(cursor, str):
            raise ValueError("公开目录游标无效")
        if cursor:
            if not _TOKEN.fullmatch(cursor):
                raise ValueError("公开目录游标无效，请重新搜索")
            with self._lock:
                state = self._pending.get(cursor)
            if state is None or time.monotonic() - state.created >= CURSOR_TTL or state.query != query:
                raise ValueError("公开目录游标已失效或搜索词不一致，请重新搜索")
            if state.items:
                return self._render(query, state.items, state.next_url, limit, cancel, deadline)
            url = state.next_url
        else:
            url = ORIGIN + "/ebooks" + ("?" + urlencode({"query": query}) if query else "")
        expected, _ = _search_url(url, query)
        final, tree = self._read(url, deadline=deadline, cancel=cancel, proxy=proxy)
        if _search_url(final, query)[0] != expected:
            raise ValueError("公开目录响应跳到了未请求的页面")
        items, next_url = _cards(tree, final, query, cancel, deadline)
        return self._render(query, items, next_url, limit, cancel, deadline)

    def detail(self, item, *, cancel=None, timeout=25, proxy=None):
        deadline = _deadline(timeout)
        _check(cancel, deadline)
        if (not isinstance(item, CatalogItem) or item.provider_id != PROVIDER or item.kind != "ebooks"
                or item.redacted or _book_url(item.source_url) != item.item_id):
            raise ValueError("作品不属于所选 Standard Ebooks 书目")
        source = _book_url(item.source_url)
        final, tree = self._read(source, deadline=deadline, cancel=cancel, proxy=proxy)
        if _book_url(final) != source:
            raise ValueError("公开书籍详情与所选作品不一致")
        article = _one((n for n in tree.nodes() if n.tag == "article" and n.has("typeof", "schema:Book")), "公开书籍详情结构变动")
        if _book_url(urljoin(final, article.attrs.get("about", ""))) != source:
            raise ValueError("公开书籍详情身份不一致")
        identities = tuple(n.attrs.get("content", "") for n in article.children
                           if isinstance(n, _Node) and n.tag == "meta" and n.has("property", "schema:url"))
        if identities and any(_book_url(v) != source for v in identities):
            raise ValueError("公开书籍详情声明了其他作品")
        read = _one((n for n in article.nodes() if n.attrs.get("id") == "read-free"), "公开书籍缺少访问条件")
        categories = _meta(read, "schema:category")
        free = categories == ("nologinrequired",)
        license_urls = _meta(read, "schema:license")
        warnings = [_text(n.text(), 1536) for n in read.nodes() if n.has("class", "us-pd-warning")]
        license_text = _text(" ".join((*warnings, *license_urls)), 2048)
        descriptions = [n for n in article.nodes() if n.has("property", "schema:description") and n.tag == "div"]
        description = _text(descriptions[0].text(), 2048) if descriptions else _text(" ".join(_meta(article, "schema:abstract")), 2048)
        download = _one((n for n in read.nodes() if n.attrs.get("id") == "download"), "公开书籍缺少文件选项")
        encodings = [n for n in download.nodes() if n.has("property", "schema:encoding") and n.has("typeof", "schema:MediaObject")]
        if len(encodings) > 32:
            raise ValueError("公开书籍文件选项过多")
        rows, seen = [], set()
        for encoding in encodings:
            _check(cancel, deadline)
            links = [n for n in encoding.nodes() if n.tag == "a" and n.has("property", "schema:contentUrl")]
            link = _one(links, "公开文件链接结构不明确")
            url = urljoin(final, link.attrs.get("href", ""))
            p = _https(url)
            filename = p.path.rsplit("/", 1)[-1]
            if (p.query or p.path != urlsplit(source).path + "/downloads/" + filename
                    or not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", filename)):
                raise ValueError("公开文件地址不属于所选作品")
            # Standard Ebooks serves a short HTML “download started” page at
            # the plain URL; the same path with ?source=download is the file.
            url = p._replace(query="source=download").geturl()
            p = _https(url)
            mime_values = _meta(encoding, "schema:encodingFormat")
            if len(mime_values) > 1:
                raise ValueError("公开文件声明了多个 MIME")
            mime = mime_values[0].partition(";")[0].strip().lower() if mime_values else ""
            filename = p.path.rsplit("/", 1)[-1].casefold()
            format_name = next((suffix for suffix in _MIMES if filename.endswith("." + suffix)), "")
            if filename.endswith(".kepub.epub"):
                # KEPUB is an EPUB zip; save it with the standard extension while
                # the menu still shows the source filename for identification.
                format_name = "epub"
            drm = format_name in ("acsm", "lcpl")
            consistent = bool(format_name and mime in _MIMES[format_name])
            availability = ("public" if free and consistent and format_name in
                            ("epub", "pdf", "azw3", "mobi") else "unavailable")
            note = description
            if drm:
                availability, note = "protected", "来源提供授权/保护文件，无法作为公开电子书保存。"
            elif not free:
                availability = "needs_auth" if any("login" in c.casefold() and c != "nologinrequired" for c in categories) else "unavailable"
                note = "来源未明确声明此文件免登录开放访问。 " + description
            elif not consistent:
                note = "来源的文件后缀与 MIME 不一致或未声明，未启用保存。 " + description
            elif format_name in ("azw3", "mobi"):
                note = "来源提供的 Kindle 格式；保存后可用 Kindle/Calibre 打开。 " + description
            elif format_name not in ("epub", "pdf"):
                note = "此来源格式可查看；应用内保存器当前仅支持 EPUB/PDF/MOBI/AZW3。 " + description
            stable = hashlib.sha256((p.path + "\0" + format_name + "\0" + mime).encode("utf-8")).hexdigest()[:24]
            if stable in seen:
                continue
            seen.add(stable)
            rows.append(DownloadOption(PROVIDER, item.item_id, stable,
                                       title=_text(link.text()) or filename, url=url, format=format_name,
                                       mime=mime, availability=availability, source_url=source,
                                       license=license_text, drm=drm, note=_text(note, 4096),
                                       evidence=("source:public-html-book-metadata", "access:nologinrequired" if free else "access:unconfirmed")))
        _check(cancel, deadline)
        return tuple(rows)
