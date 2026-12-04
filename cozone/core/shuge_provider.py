"""Shuge's public WordPress catalogue and explicitly published PDF shares.

No website script is executed. The download page's public ``yun`` and ``sj``
identifiers select the publisher's OpenList file-share route; a bounded real PDF
probe is required before an option is exposed as public. A probe is not a full
file verdict: the ordinary collection worker still validates the complete PDF.
"""
from __future__ import annotations

from collections import OrderedDict
from html.parser import HTMLParser
import hashlib
import json
import math
import re
from threading import RLock
import time
from urllib.parse import parse_qs, urlencode, urlsplit

from .aggregation_http import fetch_document
from .aggregation_models import CatalogItem, DownloadOption, ProviderInfo, SearchPage
from .ebook_validation import MAX_FILE_BYTES
from .media_transport import MediaCancelled, probe_media

MAX_BODY = 4 * 1024 * 1024
MAX_ITEMS = 50
MAX_HTML = 2 * 1024 * 1024
_ORIGIN = "https://www.shuge.org"
_SEARCH = _ORIGIN + "/wp-json/wp/v2/search"
_DETAIL = _ORIGIN + "/wp-json/wp/v2/portfolio/"
_SHARE = re.compile(r"[A-Za-z0-9_-]{4,64}\Z", re.ASCII)
_SHORT = re.compile(r"/[A-Za-z0-9_-]{1,80}/?\Z", re.ASCII)
_MIRRORS = (("yun", "yun.shuge.org", "原大PDF", True),
            ("sj", "du.shuge.org", "轻量PDF（手机优化）", False))


def _check(cancel, deadline):
    if cancel is not None and cancel():
        raise MediaCancelled("书格查询已取消")
    if time.monotonic() >= deadline:
        raise TimeoutError("书格查询超时，请重试或选择其他来源")


def _deadline(timeout):
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("书格查询时限无效")
    return time.monotonic() + min(float(timeout), 25.0)


def _query(value):
    if (not isinstance(value, str) or len(value.encode("utf-8")) > 1024
            or any(ord(c) < 32 or ord(c) == 127 for c in value)):
        raise ValueError("书格搜索词无效或过长")
    return value.strip()


def _proxy_scope(proxy):
    if proxy is None:
        return "direct"
    if not isinstance(proxy, str) or len(proxy) > 8192:
        raise ValueError("书格代理地址格式无效")
    return hashlib.sha256(proxy.encode("utf-8")).hexdigest()


def _text(value, maximum=2048):
    return (" ".join(value.split()).encode("utf-8")[:maximum].decode("utf-8", "ignore")
            if isinstance(value, str) else "")


class _Page(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts, self.links = [], []
        self._hidden = 0
        self._anchor = None

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._hidden += 1
        if self._hidden:
            return
        if tag == "a":
            attrs = dict(attrs)
            self._anchor = {"href": attrs.get("href", ""), "text": ""}
            self.links.append(self._anchor)
        elif tag in ("br", "p", "li", "div", "h1", "h2", "h3", "h4"):
            self.parts.append(" ")

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self._hidden:
            self._hidden -= 1
        if tag == "a":
            self._anchor = None
        if not self._hidden and tag in ("p", "li", "div", "h1", "h2", "h3", "h4"):
            self.parts.append(" ")

    def handle_data(self, data):
        if not self._hidden:
            self.parts.append(data)
            if self._anchor is not None:
                self._anchor["text"] += data


def _page(value):
    if not isinstance(value, str) or len(value.encode("utf-8")) > MAX_HTML:
        raise ValueError("书格作品说明无效或过长")
    result = _Page()
    result.feed(value)
    return result


def _plain(value, maximum=2048):
    return _text("".join(_page(value).parts), maximum)


def _url(value, hosts, path=None):
    if (not isinstance(value, str) or len(value) > 8192 or not value
            or any(ord(c) < 33 or ord(c) == 127 for c in value) or "\\" in value):
        raise ValueError("书格返回的来源地址无效")
    parts = urlsplit(value)
    if (parts.scheme != "https" or parts.hostname not in hosts
            or parts.username is not None or parts.password is not None
            or parts.port not in (None, 443) or parts.fragment
            or path is not None and parts.path != path):
        raise ValueError("书格来源地址不属于公开服务")
    return parts


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("书格目录含重复字段")
        result[key] = value
    return result


def _cursor(query, limit, page):
    digest = hashlib.sha256(query.encode("utf-8")).hexdigest()
    return json.dumps(["shuge-v1", digest, limit, page], separators=(",", ":"))


def _page_number(cursor, query, limit):
    if cursor == "":
        return 1
    if not isinstance(cursor, str) or len(cursor.encode("utf-8")) > 1400:
        raise ValueError("书格翻页标记无效")
    try:
        value = json.loads(cursor)
        digest = hashlib.sha256(query.encode("utf-8")).hexdigest()
        if (not isinstance(value, list) or len(value) != 4 or value[:3] != ["shuge-v1", digest, limit]
                or type(value[2]) is not int or type(value[3]) is not int or not 1 <= value[3] <= 10000):
            raise ValueError
        return value[3]
    except (ValueError, TypeError):
        raise ValueError("书格翻页条件已变化，请重新搜索") from None


class ShugeProvider:
    """Public ancient-book PDF provider; constructing it performs no I/O."""

    def __init__(self, fetch=None, *, probe=None, provider_id="shuge", name="书格（公开古籍PDF）"):
        self.info = ProviderInfo(provider_id, name, "ebooks", _ORIGIN,
            "公开古籍与艺术文献。公开原大／轻量PDF经实际响应确认后可选；部分文件较大。")
        self._fetch = fetch or fetch_document
        self._probe = probe or probe_media
        if not callable(self._fetch) or not callable(self._probe):
            raise TypeError("书格请求接口必须可调用")
        self._cache = OrderedDict()
        self._lock = RLock()

    def _cached(self, key):
        with self._lock:
            entry = self._cache.get(key)
            if entry is not None and entry[0] > time.monotonic():
                self._cache.move_to_end(key)
                return entry[1]
            self._cache.pop(key, None)
        return None

    def _remember(self, key, value):
        with self._lock:
            self._cache[key] = (time.monotonic() + 60.0, value)
            self._cache.move_to_end(key)
            while len(self._cache) > 24:
                self._cache.popitem(last=False)

    def _get(self, url, cancel, deadline, proxy, *, hosts, path=None, json_body=True):
        _check(cancel, deadline)
        result = self._fetch(url, cancel=cancel, timeout=max(0.01, deadline-time.monotonic()),
                             max_bytes=MAX_BODY, proxy=proxy)
        _check(cancel, deadline)
        _url(result.url, hosts, path)
        body = result.body
        if (not isinstance(body, bytes) or len(body) > MAX_BODY
                or getattr(result, "body_truncated", False)):
            raise ValueError("书格目录响应过长或不完整")
        if not json_body:
            return body.decode("utf-8"), result
        try:
            return json.loads(body.decode("utf-8-sig"), object_pairs_hook=_object,
                parse_constant=lambda _: (_ for _ in ()).throw(ValueError("书格目录数字无效"))), result
        except (ValueError, UnicodeError, RecursionError):
            raise ValueError("书格没有返回有效目录JSON") from None

    def search(self, query, *, cursor="", limit=25, cancel=None, timeout=25, proxy=None):
        deadline = _deadline(timeout)
        _check(cancel, deadline)
        query = _query(query)
        if type(limit) is not int or not 1 <= limit <= MAX_ITEMS:
            raise ValueError("书格每页数量须为1至50")
        page = _page_number(cursor, query, limit)
        if not query:
            return SearchPage(self.info.id, (), warnings=("请输入书名或古籍关键词。",))
        key = ("search", query, limit, page, _proxy_scope(proxy))
        cached = self._cached(key)
        if cached is not None:
            return cached
        url = _SEARCH + "?" + urlencode({"search": query, "type": "post", "subtype": "portfolio",
                                         "per_page": limit, "page": page})
        value, response = self._get(url, cancel, deadline, proxy,
            hosts={"www.shuge.org", "shuge.org"}, path="/wp-json/wp/v2/search")
        if not isinstance(value, list) or len(value) > limit:
            raise ValueError("书格搜索结果结构无效")
        rows, seen = [], set()
        for entry in value:
            _check(cancel, deadline)
            if not isinstance(entry, dict) or entry.get("subtype") != "portfolio":
                continue
            number = entry.get("id")
            if type(number) is not int or not 1 <= number < 10**12 or number in seen:
                continue
            try:
                page_url = entry.get("url", "")
                _url(page_url, {"www.shuge.org", "shuge.org"})
                if not urlsplit(page_url).path.startswith("/view/"):
                    continue
                title = _plain(entry.get("title", ""))
                if not title:
                    continue
                rows.append(CatalogItem(self.info.id, str(number), "ebooks", title,
                    language="zh", source_url=page_url,
                    description="读取详情后确认公开PDF版本、文件大小及来源许可。",
                    evidence=("shuge:wordpress-search",)))
                seen.add(number)
            except (ValueError, TypeError):
                continue
        headers = {str(k).lower(): v for k, v in getattr(response, "headers", {}).items()}
        total_pages = headers.get("x-wp-totalpages", "")
        next_cursor, warnings, truncated = "", [], False
        if isinstance(total_pages, str) and re.fullmatch(r"[0-9]{1,5}", total_pages):
            if page < min(int(total_pages), 10000):
                next_cursor = _cursor(query, limit, page + 1)
        elif len(value) == limit:
            truncated = True
            warnings.append("当前响应未提供总页数，仅显示首批匹配；可细化搜索词。")
        if value and len(rows) != len(value):
            warnings.append("已跳过无效或非作品目录条目。")
        result = SearchPage(self.info.id, tuple(rows), next_cursor, tuple(warnings), truncated)
        self._remember(key, result)
        return result

    def detail(self, item, *, cancel=None, timeout=25, proxy=None):
        deadline = _deadline(timeout)
        _check(cancel, deadline)
        if (not isinstance(item, CatalogItem) or item.provider_id != self.info.id or item.kind != "ebooks"
                or item.redacted or not re.fullmatch(r"[1-9][0-9]{0,11}", item.item_id)):
            raise ValueError("所选条目不是有效的书格作品")
        key = ("detail", item.item_id, _proxy_scope(proxy))
        cached = self._cached(key)
        if cached is not None:
            return cached
        number = item.item_id
        post, _ = self._get(_DETAIL + number, cancel, deadline, proxy,
            hosts={"www.shuge.org", "shuge.org"}, path="/wp-json/wp/v2/portfolio/" + number)
        if not isinstance(post, dict) or type(post.get("id")) is not int or str(post["id"]) != number:
            raise ValueError("书格作品身份不一致")
        source_url = post.get("link", "")
        _url(source_url, {"www.shuge.org", "shuge.org"})
        if not urlsplit(source_url).path.startswith("/view/"):
            raise ValueError("书格作品页地址无效")
        content = post.get("content", {})
        parsed = _page(content.get("rendered", "") if isinstance(content, dict) else "")
        license_url = next((row["href"] for row in parsed.links
                           if row["href"].startswith("https://creativecommons.org/licenses/")), "")
        download = ""
        for row in parsed.links:
            if _text(row["text"]) != "下载链接":
                continue
            try:
                parts = _url(row["href"], {"s.shuge.org"})
                if _SHORT.fullmatch(parts.path) and not parts.query:
                    download = row["href"]
                    break
            except ValueError:
                continue
        if not download:
            return (DownloadOption(self.info.id, number, "no-public-file", source_url=source_url,
                note="作品未提供可识别的公开下载入口，可查看来源网页。"),)
        _, choice = self._get(download, cancel, deadline, proxy, hosts={"f.shuge.org"}, json_body=False)
        parts = _url(choice.url, {"f.shuge.org"})
        if not re.fullmatch(r"/dl/[34]/?", parts.path):
            raise ValueError("书格下载选择页路径无效")
        try:
            params = parse_qs(parts.query, keep_blank_values=True, max_num_fields=32)
        except ValueError:
            raise ValueError("书格下载选择参数无效") from None
        options = []
        probe_failed = False
        for field, host, title, original in _MIRRORS:
            values = params.get(field, [])
            if not values or values == [""]:
                continue
            if len(values) != 1 or not _SHARE.fullmatch(values[0]):
                continue
            share = values[0]
            target = f"https://{host}/sd/{share}"
            identifier = field + "-" + share
            _check(cancel, deadline)
            try:
                result = self._probe(target, cancel=cancel, timeout=max(0.01, deadline-time.monotonic()),
                    io_timeout=min(10.0, max(0.01, deadline-time.monotonic())), proxy=proxy,
                    referer="https://" + host + "/")
                _check(cancel, deadline)
                prefix = result.prefix
                size = result.total_bytes
                mime = result.content_type.partition(";")[0].strip().lower()
                if (result.status != 200 or not isinstance(prefix, bytes) or len(prefix) > 4096
                        or b"%PDF-" not in prefix[:1024] or mime not in ("application/pdf", "application/octet-stream")
                        or size is not None and (type(size) is not int or not 0 < size <= (1 << 63)-1)):
                    raise ValueError("未确认实际PDF响应")
                if size is not None and size > MAX_FILE_BYTES:
                    options.append(DownloadOption(self.info.id, number, identifier, title, format="pdf",
                        mime="application/pdf", size_bytes=size, source_url=source_url,
                        license=license_url, is_original=original,
                        note=f"该PDF超过当前{MAX_FILE_BYTES // (1024**2)}MiB单文件结构核验上限，请选择较小版本或其他来源。"))
                    continue
                options.append(DownloadOption(self.info.id, number, identifier, title, target,
                    "pdf", "application/pdf", size_bytes=size, availability="public", source_url=source_url,
                    license=license_url, is_original=original,
                    evidence=("shuge:published-download-choice", "openlist:public-file-share", "probe:pdf-prefix"),
                    note="公开文件响应已确认；保存时仍会校验完整PDF。" if original
                         else "来源提供的手机优化版本；保存时仍会校验完整PDF。"))
            except MediaCancelled:
                raise
            except Exception as error:
                if getattr(error, "cleanup_uncertain", False):
                    raise
                _check(cancel, deadline)
                probe_failed = True
                options.append(DownloadOption(self.info.id, number, identifier, title, format="pdf",
                    source_url=source_url, license=license_url, is_original=original,
                    note="此公开镜像当前未能确认PDF响应，请选择其他版本或重试。"))
        if not options:
            options.append(DownloadOption(self.info.id, number, "website-only", source_url=source_url,
                note="此作品只提供云盘或其他入口，当前不能确认直接PDF文件，可查看来源网页。"))
        result = tuple(options)
        # A failed mirror must be probed again when the user explicitly retries.
        # Caching unavailable results here would make the retry action inert.
        if not probe_failed:
            self._remember(key, result)
        return result


__all__ = ["ShugeProvider"]
