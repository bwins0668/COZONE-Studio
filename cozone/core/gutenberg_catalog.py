"""Small public Gutendex requests and explicitly listed Gutenberg mirror files.

Gutendex is an independent open-source metadata index, not a Gutenberg service.
Official OPDS contact requirements remain unchanged. Constructors perform no
I/O, caches use memory only, and file URLs come from observed mirror links.
"""
from __future__ import annotations
import base64
from collections import OrderedDict
from html.parser import HTMLParser
import hashlib
import json
import math
import re
from threading import RLock
import time
from urllib.parse import parse_qsl, unquote, urlencode, urljoin, urlsplit
import xml.etree.ElementTree as ET
from .aggregation_http import fetch_document
from .aggregation_models import CatalogItem, DownloadOption, SearchPage
from .media_transport import MediaCancelled, MediaTransportError

MIRROR = "https://gutenberg.pglaf.org"
INDEX_URL = "https://gutendex.com/books/"
CACHE_TTL = 300
_ID = re.compile(r"[1-9][0-9]{0,9}\Z")
_PG = "http://www.gutenberg.org/2009/pgterms/"
_DCT = "http://purl.org/dc/terms/"
_RDF = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
_MAX_BODY = 4 * 1024 * 1024

def _check(cancel, deadline):
    if cancel is not None and cancel():
        raise MediaCancelled("电子书查询已取消")
    if time.monotonic() >= deadline:
        raise MediaTransportError("Gutenberg目录操作超时")

def _deadline(timeout):
    if isinstance(timeout, bool):
        raise ValueError("目录超时时间无效")
    value = float(timeout)
    if not math.isfinite(value) or not 0 < value <= 120:
        raise ValueError("目录超时时间无效")
    return time.monotonic() + value

def _https(url, host="gutenberg.pglaf.org"):
    if not isinstance(url, str):
        raise ValueError("目录地址无效，未使用其他来源或HTTP降级")
    try:
        parsed = urlsplit(url)
        valid = (isinstance(url, str) and len(url) <= 8192 and parsed.scheme == "https"
                 and parsed.hostname == host and parsed.port in (None, 443)
                 and parsed.username is None and parsed.password is None and not parsed.fragment
                 and not any(ord(char) < 33 for char in url))
    except (TypeError, ValueError):
        valid = False
    if not valid:
        raise ValueError("目录地址无效，未使用其他来源或HTTP降级")
    return url

def _text(value, limit=1024):
    return " ".join(str(value or "").split()).encode("utf-8")[:limit].decode("utf-8", errors="ignore")

def _query_key(query):
    return hashlib.sha256(query.casefold().encode("utf-8")).hexdigest()[:24]

def _index_url(url, query):
    _https(url, "gutendex.com")
    parsed = urlsplit(url)
    if parsed.path not in ("/books", "/books/"):
        raise ValueError("公开索引翻页路径无效")
    pairs = parse_qsl(parsed.query, keep_blank_values=True, max_num_fields=8)
    params = dict(pairs)
    if (len(params) != len(pairs) or set(params) - {"search", "page"}
            or params.get("search", "") != query
            or not re.fullmatch(r"[1-9][0-9]{0,3}", params.get("page", "1"))):
        raise ValueError("公开索引翻页不属于当前搜索")
    return url

def _cursor(url, offset, query, snapshot):
    raw = json.dumps(dict(url=url, offset=offset, query=_query_key(query), snapshot=snapshot),
                     separators=(",", ":")).encode()
    return "gdx:" + base64.urlsafe_b64encode(raw).decode().rstrip("=")

def _read_cursor(value, query):
    try:
        if not isinstance(value, str) or not value.startswith("gdx:") or len(value) > 8192:
            raise ValueError("cursor")
        encoded = value[4:]
        raw = base64.b64decode(encoded + "=" * (-len(encoded) % 4), altchars=b"-_", validate=True)
        data = json.loads(raw)
        if (not isinstance(data, dict) or set(data) != {"url", "offset", "query", "snapshot"}
                or data["query"] != _query_key(query) or type(data["offset"]) is not int
                or not 0 <= data["offset"] <= 100 or not isinstance(data["snapshot"], str)
                or not re.fullmatch(r"[0-9a-f]{64}", data["snapshot"])
                or data["snapshot"] == "0" * 64 and data["offset"] != 0):
            raise ValueError("cursor")
        return _index_url(data["url"], query), data["offset"], data["snapshot"]
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise ValueError("索引已更新或翻页无效，请重新搜索") from None

def _json(body):
    try:
        def constant(_):
            raise ValueError("非有限数值")
        data = json.loads(body.decode("utf-8-sig"), parse_constant=constant)
    except (ValueError, UnicodeError, RecursionError) as error:
        raise ValueError("公开索引没有返回有效JSON") from error
    stack, nodes = [(data, 0)], 0
    while stack:
        value, depth = stack.pop()
        nodes += 1
        if nodes + len(stack) > 20000 or depth > 16:
            raise ValueError("公开索引结构超出预算")
        if isinstance(value, dict):
            if len(value) > 128:
                raise ValueError("公开索引字段过多")
            stack.extend((child, depth + 1) for child in value.values())
        elif isinstance(value, list):
            if len(value) > 1024:
                raise ValueError("公开索引列表过大")
            stack.extend((child, depth + 1) for child in value)
    if not isinstance(data, dict) or not isinstance(data.get("results"), list) or len(data["results"]) > 100:
        raise ValueError("公开索引结果结构无效")
    return data

def _items(data):
    rows, seen = [], set()
    for book in data["results"]:
        if not isinstance(book, dict) or type(book.get("id")) is not int or not _ID.fullmatch(str(book["id"])):
            continue
        number = str(book["id"])
        title = _text(book.get("title"))
        if number in seen or not title or book.get("media_type", "Text") != "Text":
            continue
        seen.add(number)
        authors, languages = book.get("authors", []), book.get("languages", [])
        if not isinstance(authors, list) or not isinstance(languages, list):
            continue
        creators = tuple(_text(author.get("name"), 512) for author in authors[:16]
                         if isinstance(author, dict) and isinstance(author.get("name"), str) and author["name"].strip())
        rows.append(CatalogItem("gutenberg", number, "ebooks", title, creators=creators,
            language=_text("; ".join(value for value in languages[:16] if isinstance(value, str)), 128),
            source_url=f"https://www.gutenberg.org/ebooks/{number}",
            description="Gutendex独立公开索引；实际文件与权利在官方Gutenberg镜像详情核对。",
            evidence=("gutendex:public-metadata-index", "gutenberg:book-id:" + number)))
    return tuple(rows)

class _Tree(ET.TreeBuilder):
    def __init__(self):
        super().__init__()
        self.depth = self.nodes = 0

    def doctype(self, *_):
        raise ValueError("RDF不接受DTD或实体")

    def start(self, tag, attrs):
        self.depth += 1
        self.nodes += 1
        if self.depth > 32 or self.nodes > 8192 or len(attrs) > 32:
            raise ValueError("RDF元数据超出预算")
        return super().start(tag, attrs)

    def end(self, tag):
        self.depth -= 1
        return super().end(tag)


def _rdf(body, number):
    try:
        root = ET.fromstring(body, parser=ET.XMLParser(target=_Tree()))
    except (ET.ParseError, RecursionError) as error:
        raise ValueError("官方RDF元数据无效") from error
    rows = root.findall(f"{{{_PG}}}ebook")
    expected = (f"ebooks/{number}", f"https://www.gutenberg.org/ebooks/{number}",
                f"http://www.gutenberg.org/ebooks/{number}")
    if len(rows) != 1 or rows[0].get(f"{{{_RDF}}}about") not in expected:
        raise ValueError("官方RDF作品编号与所选作品不一致")
    for node in (root, rows[0]):
        base = node.get("{http://www.w3.org/XML/1998/namespace}base", "")
        if base and base not in ("http://www.gutenberg.org/", "https://www.gutenberg.org/"):
            raise ValueError("官方RDF声明了不匹配的身份基础地址")
    ebook = rows[0]
    rights = _text(ebook.findtext(f"{{{_DCT}}}rights"))
    title = _text(ebook.findtext(f"{{{_DCT}}}title"))
    if not title:
        raise ValueError("官方RDF缺少作品标题")
    return title, rights


class _Directory(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links, self.tags, self.sizes = [], 0, {}
        self._last_link = ""

    def handle_starttag(self, tag, attrs):
        self.tags += 1
        if self.tags > 4096:
            raise ValueError("镜像目录超出解析预算")
        if tag.lower() == "a":
            values = [value for key, value in attrs if key.lower() == "href"]
            if len(values) == 1 and isinstance(values[0], str) and len(values[0]) <= 8192:
                self.links.append(values[0])
                self._last_link = values[0]
                if len(self.links) > 512:
                    raise ValueError("镜像目录链接过多")

    def handle_data(self, data):
        match = re.fullmatch(r"\s*\d{2}-[A-Za-z]{3}-\d{4}\s+\d{2}:\d{2}\s+(\d+)\s*", data)
        if match and self._last_link and len(match[1]) <= 14:
            self.sizes[self._last_link] = int(match[1])


class GutenbergCatalog:
    """Inert helper with at most four bounded metadata pages in memory."""

    def __init__(self, fetch=None):
        self._fetch = fetch or fetch_document
        self._cache = OrderedDict()
        self._lock = RLock()

    def search(self, query, *, cursor="", limit=25, cancel=None, timeout=25, proxy=None):
        if (not isinstance(query, str) or len(query.encode("utf-8")) > 1024
                or any(ord(char) < 32 for char in query) or not isinstance(cursor, str)
                or type(limit) is not int or not 1 <= limit <= 50):
            raise ValueError("目录搜索或翻页参数无效")
        query, deadline = query.strip(), _deadline(timeout)
        _check(cancel, deadline)
        offset, expected = 0, ""
        url = INDEX_URL + "?" + urlencode({"search": query})
        if cursor:
            url, offset, expected = _read_cursor(cursor, query)
        with self._lock:
            cached = self._cache.get(url)
        if cached is None or time.monotonic() - cached[0] >= CACHE_TTL:
            body = self._metadata(_index_url(url, query), cancel, deadline, proxy, host="gutendex.com")
            data = _json(body)
            _check(cancel, deadline)
            items, snapshot = _items(data), hashlib.sha256(body).hexdigest()
            _check(cancel, deadline)
            next_url, warning = data.get("next"), ""
            if next_url:
                try:
                    next_url = _index_url(next_url, query)
                    current_page = int(dict(parse_qsl(urlsplit(url).query)).get("page", "1"))
                    next_page = int(dict(parse_qsl(urlsplit(next_url).query)).get("page", "1"))
                    if next_page <= current_page:
                        raise ValueError("nonprogress")
                except (ValueError, TypeError):
                    next_url, warning = "", "来源后续页地址无效，未跟随降级或其他搜索。"
            else:
                next_url = ""
            cached = (time.monotonic(), items, snapshot, next_url, warning)
            _check(cancel, deadline)
            with self._lock:
                self._cache[url] = cached
                self._cache.move_to_end(url)
                while len(self._cache) > 4:
                    self._cache.popitem(last=False)
        _, items, snapshot, next_url, warning = cached
        if expected not in ("", "0" * 64) and expected != snapshot:
            raise ValueError("公开索引已更新，请重新搜索")
        if offset > len(items):
            raise ValueError("公开索引翻页位置无效")
        next_cursor = ""
        if offset + limit < len(items):
            next_cursor = _cursor(url, offset + limit, query, snapshot)
        elif next_url:
            next_cursor = _cursor(next_url, 0, query, "0" * 64)
        warnings = ("书目来自独立公开Gutendex索引；文件在官方列名Gutenberg镜像核对。",)
        if warning:
            warnings += (warning,)
        _check(cancel, deadline)
        return SearchPage("gutenberg", items=items[offset:offset + limit], next_cursor=next_cursor,
                          warnings=warnings, truncated=bool(warning))

    def _metadata(self, url, cancel, deadline, proxy, *, host="gutenberg.pglaf.org"):
        _check(cancel, deadline)
        response = self._fetch(_https(url, host), cancel=cancel, proxy=proxy,
                               timeout=max(0.01, deadline - time.monotonic()), max_bytes=4 * 1024 * 1024)
        _https(response.url, host)
        requested, final = urlsplit(url), urlsplit(response.url)
        if host == "gutendex.com":
            query = dict(parse_qsl(requested.query)).get("search", "")
            _index_url(response.url, query)
            requested_page = dict(parse_qsl(requested.query)).get("page", "1")
            final_page = dict(parse_qsl(final.query)).get("page", "1")
            if int(requested_page) != int(final_page):
                raise ValueError("公开索引响应页码与请求不一致")
        elif final.path != requested.path or final.query != requested.query:
            raise ValueError("镜像元数据响应与所选作品路径不一致")
        if not isinstance(response.body, bytes) or len(response.body) > 4 * 1024 * 1024:
            raise ValueError("镜像元数据响应过大或无效")
        _check(cancel, deadline)
        return response.body

    def detail(self, item, *, cancel=None, timeout=25, proxy=None):
        if (not isinstance(item, CatalogItem) or item.provider_id != "gutenberg" or item.kind != "ebooks"
                or not _ID.fullmatch(item.item_id)
                or item.source_url != f"https://www.gutenberg.org/ebooks/{item.item_id}"):
            raise ValueError("Gutenberg作品身份无效")
        deadline, number = _deadline(timeout), item.item_id
        directory = f"{MIRROR}/cache/epub/{number}/"
        title, rights = _rdf(self._metadata(directory + f"pg{number}.rdf", cancel, deadline, proxy), number)
        listing = self._metadata(directory, cancel, deadline, proxy)
        parser = _Directory()
        try:
            parser.feed(listing.decode("utf-8"))
            parser.close()
        except UnicodeError as error:
            raise ValueError("镜像目录不是UTF-8") from error
        _check(cancel, deadline)
        options, seen = [], set()
        for href in parser.links:
            _check(cancel, deadline)
            try:
                url = _https(urljoin(directory, href))
                parsed = urlsplit(url)
                filename = unquote(parsed.path.removeprefix(f"/cache/epub/{number}/"))
                if (not parsed.path.startswith(f"/cache/epub/{number}/") or parsed.fragment
                        or "/" in filename or "\\" in filename or not re.match(rf"pg{number}[._-]", filename)
                        or any(ord(char) < 32 for char in filename)):
                    continue
                format = ("epub" if filename.lower().endswith(".epub")
                          else "pdf" if filename.lower().endswith(".pdf") else "")
                if not format or filename in seen:
                    continue
                seen.add(filename)
                options.append(DownloadOption("gutenberg", number, hashlib.sha256(filename.encode()).hexdigest()[:24],
                    title=filename, url=url, format=format,
                    mime="application/epub+zip" if format == "epub" else "application/pdf",
                    size_bytes=parser.sizes.get(href), availability="public", source_url=item.source_url,
                    license=rights, is_original=False,
                    evidence=("gutenberg:official-mirror-directory", "gutenberg:rdf-id:" + number),
                    note=f"官方列名镜像实际文件；RDF标题：{title}。实际结构在保存前验证。"))
            except ValueError:
                continue
        options.sort(key=lambda option: (option.format != "epub", option.title != f"pg{number}.epub",
                                          option.size_bytes if option.size_bytes is not None else 2 ** 63,
                                          option.title))
        _check(cancel, deadline)
        return tuple(options) or (DownloadOption("gutenberg", number, "unavailable", title=title,
            availability="unavailable", source_url=item.source_url, license=rights,
            evidence=("gutenberg:official-mirror-directory",),
            note="当前镜像目录没有已观察的EPUB/PDF文件，未猜测文件名。"),)
