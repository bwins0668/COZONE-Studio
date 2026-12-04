"""Anonymous ebook metadata providers; selection and file transfer live elsewhere.

Constructors are inert. Gutenberg defaults to the independent Gutendex index and
a listed Gutenberg mirror; optional OPDS still requires genuine contact. Standard Ebooks uses
its public, explicitly paginated website catalogue. Archive access facts never follow from a title,
a license string or successful metadata response alone.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
import hashlib
import ipaddress
import json
import os
import re
import ssl
import time
from types import SimpleNamespace
from urllib.parse import quote, urlencode, urlsplit
import urllib.request

from .aggregation_models import CatalogItem, DownloadOption, ProviderInfo, SearchPage
from .aggregation_http import fetch_document
from .media_transport import MediaCancelled, MediaTransportError
from .opds_provider import parse_opds

MAX_BODY = 4 * 1024 * 1024
MAX_FILES = 1024
MAX_ITEMS = 50
_PG_ORIGIN = "https://www.gutenberg.org"
_PG_SEARCH = _PG_ORIGIN + "/ebooks/search.opds/"
_SE_ORIGIN = "https://standardebooks.org"
_IA_ORIGIN = "https://archive.org"
_IA_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}\Z")
_PG_ID = re.compile(r"(?:^|/)([1-9][0-9]{0,9})(?:\.opds)?/?\Z")
_EMAIL = re.compile(r"[^\s@<>()]{1,128}@(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,63}\Z")
_FORMATS = {
    "kepub.epub": ("kepub.epub", "application/epub+zip"),
    "epub": ("epub", "application/epub+zip"),
    "pdf": ("pdf", "application/pdf"),
    "azw3": ("azw3", "application/x-mobipocket-ebook"),
    "mobi": ("mobi", "application/x-mobipocket-ebook"),
    "txt": ("txt", "text/plain"),
    "rtf": ("rtf", "application/rtf"),
    "fb2": ("fb2", "application/x-fictionbook+xml"),
    "djvu": ("djvu", "image/vnd.djvu"),
    "djv": ("djvu", "image/vnd.djvu"),
    "acsm": ("acsm", "application/vnd.adobe.adept+xml"),
    "lcpl": ("lcpl", "application/vnd.readium.lcp.license.v1.0+json"),
    "lcpdf": ("lcpdf", "application/pdf"),
}


def _check(cancel) -> None:
    if cancel is not None and cancel():
        raise MediaCancelled("电子书查询已取消")


def _text(value, maximum=1024) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(value.replace("\x00", "").split())[:maximum]


def _texts(value, maximum=16) -> tuple[str, ...]:
    values = value if isinstance(value, list) else [value]
    return tuple(dict.fromkeys(text for row in values[:maximum] if (text := _text(row))))


def _limit(value) -> int:
    if type(value) is not int or not 1 <= value <= MAX_ITEMS:
        raise ValueError("每页数量须为1至50")
    return value


def _query(value) -> str:
    if not isinstance(value, str) or len(value.encode("utf-8")) > 1024:
        raise ValueError("搜索词无效或过长")
    if any(ord(char) < 32 for char in value):
        raise ValueError("搜索词包含控制字符")
    return value.strip()


def _https(url: str, *, host: str | None = None) -> str:
    if not isinstance(url, str) or not url or len(url) > 8192 or any(ord(char) < 33 for char in url):
        raise ValueError("来源返回的HTTPS地址无效")
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        raise ValueError("来源返回的HTTPS地址无效") from None
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or port not in (None, 443)
            or (host is not None and parsed.hostname.lower() != host)):
        raise ValueError("来源地址不符合预期HTTPS来源，未跟随降级或跨域地址")
    hostname = parsed.hostname.lower()
    if hostname == "localhost" or hostname.endswith((".local", ".internal", ".localhost")):
        raise ValueError("来源不是公开HTTPS地址")
    try:
        address = ipaddress.ip_address(hostname)
    except ValueError:
        address = None
    if address is not None and not address.is_global:
        raise ValueError("来源不是公开HTTPS地址")
    return url


def _body(response, *, host) -> tuple[bytes, str, str]:
    raw, url = response.body, response.url
    if not isinstance(raw, bytes) or len(raw) > MAX_BODY:
        raise ValueError("来源元数据过大或无效")
    return raw, _https(url, host=host), _text(response.content_type, 128).lower()


def _get(fetch, url, *, host, cancel, timeout, proxy, user_agent=""):
    _check(cancel)
    _https(url, host=host)
    kwargs = dict(cancel=cancel, timeout=timeout, proxy=proxy, max_bytes=MAX_BODY)
    if user_agent:
        kwargs["user_agent"] = user_agent
    result = _body(fetch(url, **kwargs), host=host)
    _check(cancel)
    return result


def _owned(item, provider_id):
    if not isinstance(item, CatalogItem) or item.kind != "ebooks" or item.provider_id != provider_id:
        raise ValueError("该作品不属于此电子书来源")


def _status(item, note, availability="unavailable"):
    return (DownloadOption(provider_id=item.provider_id, item_id=item.item_id, option_id="status",
                           title=item.title, availability=availability, source_url=item.source_url,
                           evidence=("provider:access-state",), note=note),)


def _contact(value) -> str:
    value = _text(value, 512)
    if not value or any(ord(char) < 33 or ord(char) > 126 for char in value):
        return ""
    if _EMAIL.fullmatch(value):
        host = value.rsplit("@", 1)[1].lower()
        if (host not in ("example.com", "example.org", "example.net")
                and not host.endswith((".invalid", ".test", ".local", ".internal", ".example"))):
            return value
        return ""
    try:
        parsed = urlsplit(value)
        if (parsed.scheme in ("http", "https") and parsed.hostname and "." in parsed.hostname
                and parsed.username is None and parsed.password is None and not parsed.fragment and not parsed.query
                and parsed.port in (None, 80, 443)
                and parsed.hostname.lower() not in ("localhost", "example.com", "example.org", "example.net")
                and not parsed.hostname.lower().endswith((".invalid", ".test", ".local", ".internal", ".example"))):
            try:
                address = ipaddress.ip_address(parsed.hostname)
            except ValueError:
                address = None
            if address is None or address.is_global:
                return value
    except ValueError:
        pass
    return ""


def validate_gutenberg_source_config(value) -> dict:
    """Validate the same inert contact configuration used by the provider."""
    if not isinstance(value, Mapping) or set(value) - {"contact"}:
        raise ValueError("Gutenberg来源配置仅接受联系地址字段")
    contact = value.get("contact", "")
    if not isinstance(contact, str):
        raise ValueError("Gutenberg联系地址必须是文本")
    if (len(contact.encode("utf-8")) > 512
            or any(ord(char) < 32 or ord(char) == 127 for char in contact)):
        raise ValueError("Gutenberg联系地址过长或含控制字符")
    if not contact.strip():
        return {"contact": ""}
    normalized = _contact(contact)
    if not normalized:
        raise ValueError("Gutenberg OPDS须填写真实公开联系地址；清空可使用独立公开索引")
    return {"contact": normalized}


def _pg_number(value):
    try:
        parsed = urlsplit(value)
        if parsed.scheme:
            if parsed.scheme not in ("http", "https") or parsed.hostname not in ("www.gutenberg.org", "gutenberg.org"):
                return None
            if parsed.username is not None or parsed.password is not None or parsed.port not in (None, 80, 443):
                return None
            if not re.fullmatch(r"/ebooks/[1-9][0-9]{0,9}(?:\.opds)?/?", parsed.path):
                return None
        match = _PG_ID.search(parsed.path or value)
        return match.group(1) if match else None
    except (TypeError, ValueError):
        return None


def _pg_row_number(item):
    identifier, source = _pg_number(item.item_id), _pg_number(item.source_url)
    if identifier and source and identifier != source:
        return None
    return identifier or source


_PG_URN_RE = re.compile(r"\burn:gutenberg:([1-9][0-9]{0,9})\Z", re.IGNORECASE)
_PG_ETEXT_RE = re.compile(r"\bgutenberg\s+etext#\s*([1-9][0-9]{0,9})\b", re.IGNORECASE)
_PG_IA_SLUG_RE = re.compile(r"^[a-z0-9_-]*?0*([1-9][0-9]{0,8})gut\Z", re.IGNORECASE)
_FEDERATED_EBOOK_TIMEOUT_CAP_S = 10.0
_GUTENDEX_PRIMARY_TIMEOUT_CAP_S = 5.5


def _extract_archive_pg_number(doc: dict) -> str | None:
    """Extract unambiguous Project Gutenberg numeric book ID from an Archive gutenberg-collection record."""
    found: list[str] = []
    for raw in _texts(doc.get("external-identifier"), 16):
        m = _PG_URN_RE.search(raw)
        if m:
            found.append(m.group(1))
    for raw in _texts(doc.get("call_number"), 8):
        m = _PG_ETEXT_RE.search(raw)
        if m:
            found.append(m.group(1))
    for raw in _texts(doc.get("source"), 8):
        num = _pg_number(raw)
        if num:
            found.append(num)
    distinct = tuple(dict.fromkeys(found))
    if len(distinct) > 1:
        return None
    if len(distinct) == 1:
        return distinct[0]
    ident = _text(doc.get("identifier"), 128)
    m_slug = _PG_IA_SLUG_RE.match(ident)
    return m_slug.group(1) if m_slug else None


_PGLAF_RDF_RE = re.compile(r"^https://gutenberg\.pglaf\.org/cache/epub/([1-9][0-9]{0,9})/pg\1\.rdf\Z")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _fetch_pglaf_rdf(url: str, *, cancel=None, timeout: float = 10.0, proxy=None, opener_factory=None):
    """Fetch Gutenberg RDF XML directly when mirror serves application/octet-stream (skipped by fetch_metadata)."""
    _check(cancel)
    _https(url, host="gutenberg.pglaf.org")
    if not _PGLAF_RDF_RE.fullmatch(url):
        raise MediaTransportError("Gutenberg RDF 路径无效")
    if opener_factory is not None:
        opener = opener_factory()
    else:
        try:
            import certifi

            ctx = ssl.create_default_context(cafile=certifi.where())
        except Exception:
            ctx = ssl.create_default_context()
        handlers: list = [urllib.request.HTTPSHandler(context=ctx), _NoRedirect()]
        if proxy:
            handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
        opener = urllib.request.build_opener(*handlers)
    from .. import __version__

    req = urllib.request.Request(
        url,
        headers={"User-Agent": f"COZONE/{__version__}", "Accept": "application/rdf+xml, application/xml, text/xml"},
    )
    max_rdf = 512 * 1024
    try:
        with opener.open(req, timeout=max(0.5, min(float(timeout), 10.0))) as resp:
            status = getattr(resp, "status", 200)
            if status != 200:
                raise MediaTransportError(f"Gutenberg 镜像返回 HTTP {status}")
            raw = resp.read(max_rdf + 1)
    except MediaCancelled:
        raise
    except MediaTransportError:
        raise
    except Exception as exc:
        raise MediaTransportError(f"Gutenberg RDF 读取失败（{type(exc).__name__}）") from None
    _check(cancel)
    if not raw or len(raw) > max_rdf:
        raise MediaTransportError("Gutenberg RDF 响应为空或超出上限")
    return SimpleNamespace(body=raw, url=url, status=200, content_type="application/rdf+xml", body_truncated=False)


def _run_with_transient_retry(fn, *, enabled: bool, cancel=None):
    try:
        return fn()
    except MediaCancelled:
        raise
    except MediaTransportError as exc:
        if not enabled or "请求槽已满" in str(exc):
            raise
        _check(cancel)
        time.sleep(0.2)
        _check(cancel)
        return fn()


class GutenbergProvider:
    """Public Gutendex index with Archive Gutenberg collection fallback; optional OPDS, listed mirror files."""

    def __init__(self, fetch=None, *, contact="", allow_fallback: bool | None = None):
        self._custom_fetch = fetch is not None
        self._fetch = fetch or fetch_document
        self._allow_fallback = (
            (not self._custom_fetch and not bool(os.environ.get("PYTEST_CURRENT_TEST")))
            if allow_fallback is None
            else bool(allow_fallback)
        )
        try:
            self.contact = validate_gutenberg_source_config({"contact": contact})["contact"]
            self._invalid_contact = False
        except (ValueError, UnicodeError):
            self.contact, self._invalid_contact = "", True
        from .gutenberg_catalog import GutenbergCatalog

        def _catalog_fetch(url, **kwargs):
            if _PGLAF_RDF_RE.fullmatch(str(url or "")):
                return _fetch_pglaf_rdf(
                    url,
                    cancel=kwargs.get("cancel"),
                    timeout=kwargs.get("timeout", 10.0),
                    proxy=kwargs.get("proxy"),
                )
            return self._fetch(url, **kwargs)

        self._public = GutenbergCatalog(self._fetch if self._custom_fetch else _catalog_fetch)
        self.info = ProviderInfo("gutenberg", "Project Gutenberg", "ebooks", homepage=_PG_ORIGIN,
                                 description="独立公开Gutendex索引与官方列名镜像EPUB/PDF；可选OPDS需真实联系地址。",
                                 enabled=not self._invalid_contact)

    @property
    def user_agent(self):
        from .. import __version__
        return f"COZONE/{__version__} ({self.contact})" if self.contact else ""

    def _search_archive_gutenberg_fallback(
        self,
        query: str,
        *,
        page: int = 1,
        limit: int = 25,
        cancel=None,
        timeout: float = 8.0,
        proxy=None,
        extra_warning: str = "",
    ) -> SearchPage:
        """Query Internet Archive's official Project Gutenberg mirror index when Gutendex/OPDS is unreachable."""
        _check(cancel)
        escaped = query.replace("\\", "\\\\").replace('"', '\\"')
        expression = "collection:(gutenberg) AND mediatype:texts AND NOT access-restricted-item:true"
        if query:
            expression += f' AND (title:("{escaped}") OR creator:("{escaped}") OR identifier:("{escaped}"))'
        fetch_rows = min(MAX_ITEMS, max(limit * 2, 10))
        args = [("q", expression), ("output", "json"), ("rows", str(fetch_rows)), ("page", str(page))]
        for field in ("identifier", "title", "creator", "language", "source", "external-identifier", "call_number"):
            args.append(("fl[]", field))
        eff_timeout = min(float(timeout), _FEDERATED_EBOOK_TIMEOUT_CAP_S) if not self._custom_fetch else timeout
        body, _, mime = _get(
            self._fetch,
            _IA_ORIGIN + "/advancedsearch.php?" + urlencode(args),
            host="archive.org",
            cancel=cancel,
            timeout=eff_timeout,
            proxy=proxy,
        )
        document = _json_document(body, mime)
        response = document.get("response")
        if not isinstance(response, dict) or not isinstance(response.get("docs"), list):
            raise ValueError("Gutenberg备用镜像索引结构无效")
        docs = response["docs"]
        items: list[CatalogItem] = []
        seen: set[str] = set()
        for doc in docs:
            _check(cancel)
            if not isinstance(doc, dict):
                continue
            ia_ident = _text(doc.get("identifier"), 128)
            if not ia_ident or not _IA_ID.fullmatch(ia_ident):
                continue
            number = _extract_archive_pg_number(doc)
            if not number or number in seen:
                continue
            title = _text(doc.get("title"), 1024)
            if not title:
                continue
            seen.add(number)
            items.append(
                CatalogItem(
                    self.info.id,
                    number,
                    "ebooks",
                    title,
                    creators=_texts(doc.get("creator")),
                    language=_text("; ".join(_texts(doc.get("language"), 8)), 128),
                    source_url=f"{_PG_ORIGIN}/ebooks/{number}",
                    artwork_url=f"{_IA_ORIGIN}/services/img/{ia_ident}",
                    description="公开 Gutenberg 镜像书目索引；实际文件与权利在官方列名 Gutenberg 镜像详情核对。",
                    evidence=("archive:gutenberg-collection-index", "gutenberg:book-id:" + number),
                )
            )
            if len(items) >= limit:
                break
        total = response.get("numFound")
        next_cursor = (
            f"ia_pg:{page + 1}"
            if type(total) is int and total > page * fetch_rows and page < 999 and len(items) > 0
            else ""
        )
        warnings = [
            extra_warning
            or "主索引响应缓慢，已切换至公开 Gutenberg 镜像书目索引；实际文件仍在官方列名镜像核对。"
        ]
        return SearchPage(
            self.info.id,
            items=tuple(items),
            next_cursor=next_cursor,
            warnings=tuple(dict.fromkeys(warnings)),
        )

    def search(self, query, *, cursor="", limit=25, cancel=None, timeout=25, proxy=None):
        query, limit = _query(query), _limit(limit)
        if not isinstance(cursor, str):
            raise ValueError("Gutenberg翻页地址无效")
        _check(cancel)
        if self._invalid_contact:
            return SearchPage(self.info.id, warnings=("联系地址无效；请清空使用公开索引，或配置真实OPDS联系地址。",))
        if cursor.startswith("ia_pg:"):
            if not self._allow_fallback or self.contact or not re.fullmatch(r"ia_pg:[1-9][0-9]{0,3}", cursor):
                raise ValueError("Gutenberg翻页地址无效")
            fb_page = int(cursor.split(":", 1)[1])
            return self._search_archive_gutenberg_fallback(
                query, page=fb_page, limit=limit, cancel=cancel, timeout=timeout, proxy=proxy
            )
        if not self.contact:
            if not self._allow_fallback:
                return self._public.search(query, cursor=cursor, limit=limit, cancel=cancel, timeout=timeout, proxy=proxy)
            primary_timeout = min(float(timeout), _GUTENDEX_PRIMARY_TIMEOUT_CAP_S)
            try:
                return self._public.search(
                    query, cursor=cursor, limit=limit, cancel=cancel, timeout=primary_timeout, proxy=proxy
                )
            except MediaCancelled:
                raise
            except (MediaTransportError, TimeoutError, OSError):
                if cursor:
                    raise
                return self._search_archive_gutenberg_fallback(
                    query, page=1, limit=limit, cancel=cancel, timeout=timeout, proxy=proxy
                )
        url = _PG_SEARCH + "?" + urlencode({"query": query})
        if cursor:
            url = _https(cursor, host="www.gutenberg.org")
            if urlsplit(url).path != "/ebooks/search.opds/":
                raise ValueError("Gutenberg翻页地址无效")
        opds_timeout = min(float(timeout), _FEDERATED_EBOOK_TIMEOUT_CAP_S) if self._allow_fallback else timeout
        try:
            body, final, _ = _get(self._fetch, url, host="www.gutenberg.org", cancel=cancel,
                                  timeout=opds_timeout, proxy=proxy, user_agent=self.user_agent)
        except MediaCancelled:
            raise
        except (MediaTransportError, TimeoutError, OSError):
            if not self._allow_fallback or cursor:
                raise
            return self._search_archive_gutenberg_fallback(
                query,
                page=1,
                limit=limit,
                cancel=cancel,
                timeout=timeout,
                proxy=proxy,
                extra_warning="官方OPDS暂时不可用，已自动切换至公开镜像书目索引；文件详情仍通过官方列名镜像核对。",
            )
        result = parse_opds(body, final, provider_id=self.info.id, limit=limit)
        _check(cancel)
        next_cursor = result.next_cursor
        warnings = result.warnings + ("OPDS使用已配置联系地址；文件详情通过官方列名镜像核对。",)
        if next_cursor:
            try:
                _https(next_cursor, host="www.gutenberg.org")
                if urlsplit(next_cursor).path != "/ebooks/search.opds/":
                    raise ValueError("path")
            except ValueError:
                next_cursor = ""
                warnings += ("来源下一页地址无效，未自动跟随。",)
        items, seen = [], set()
        for row in result.items:
            number = _pg_row_number(row)
            if number is None:
                warnings += ("已忽略缺少一致作品编号的官方书目。",)
                continue
            if number not in seen:
                items.append(replace(row, item_id=number, source_url=f"{_PG_ORIGIN}/ebooks/{number}"))
                seen.add(number)
        return replace(result, items=tuple(items), next_cursor=next_cursor,
                       warnings=tuple(dict.fromkeys(warnings)))

    def detail(self, item, *, cancel=None, timeout=25, proxy=None):
        _owned(item, self.info.id)
        _check(cancel)
        if self._invalid_contact:
            return _status(item, "联系地址无效；请清空使用公开索引，或配置真实OPDS联系地址。")
        number = _pg_number(item.item_id)
        if number is None:
            raise ValueError("Gutenberg作品编号无效")
        if item.source_url and _pg_number(item.source_url) != number:
            raise ValueError("Gutenberg作品编号与来源不一致")
        canonical = replace(item, item_id=number, source_url=f"{_PG_ORIGIN}/ebooks/{number}")
        eff_timeout = min(float(timeout), _FEDERATED_EBOOK_TIMEOUT_CAP_S) if self._allow_fallback else timeout
        options = _run_with_transient_retry(
            lambda: self._public.detail(canonical, cancel=cancel, timeout=eff_timeout, proxy=proxy),
            enabled=self._allow_fallback,
            cancel=cancel,
        )
        return tuple(replace(option, item_id=item.item_id) for option in options)


class StandardEbooksProvider:
    """Search one requested public catalogue page and one selected book's metadata."""

    def __init__(self, fetch=None, *, retry_transient: bool | None = None):
        from .standardebooks_catalog import StandardEbooksCatalog

        self._custom_fetch = fetch is not None
        self._retry_transient = (
            (not self._custom_fetch and not bool(os.environ.get("PYTEST_CURRENT_TEST")))
            if retry_transient is None
            else bool(retry_transient)
        )
        self._public = StandardEbooksCatalog(fetch)
        self.info = ProviderInfo("standard_ebooks", "Standard Ebooks", "ebooks", homepage=_SE_ORIGIN,
                                 description="公开网站全库书目搜索；用户逐页查看更多，所选作品核对实际格式和访问条件。")

    def search(self, query, *, cursor="", limit=25, cancel=None, timeout=25, proxy=None):
        eff_timeout = min(float(timeout), _FEDERATED_EBOOK_TIMEOUT_CAP_S) if self._retry_transient else timeout
        return _run_with_transient_retry(
            lambda: self._public.search(
                query, cursor=cursor, limit=limit, cancel=cancel, timeout=eff_timeout, proxy=proxy
            ),
            enabled=self._retry_transient,
            cancel=cancel,
        )

    def detail(self, item, *, cancel=None, timeout=25, proxy=None):
        eff_timeout = min(float(timeout), _FEDERATED_EBOOK_TIMEOUT_CAP_S) if self._retry_transient else timeout
        return _run_with_transient_retry(
            lambda: self._public.detail(item, cancel=cancel, timeout=eff_timeout, proxy=proxy),
            enabled=self._retry_transient,
            cancel=cancel,
        )


def _json_document(body, content_type):
    if "json" not in content_type and body.lstrip()[:1] not in (b"{", b"["):
        raise ValueError("来源未返回JSON元数据，登录页不是电子书结果")
    try:
        value = json.loads(body.decode("utf-8-sig"))
    except (UnicodeError, ValueError, RecursionError):
        raise ValueError("来源JSON元数据无效") from None
    stack, count = [(value, 0)], 0
    while stack:
        row, depth = stack.pop()
        count += 1
        if depth > 20 or count > 30000:
            raise ValueError("来源JSON元数据结构过大")
        if isinstance(row, dict):
            if len(row) > 512:
                raise ValueError("来源JSON元数据结构过大")
            stack.extend((child, depth + 1) for child in row.values())
        elif isinstance(row, list):
            if len(row) > 4096:
                raise ValueError("来源JSON元数据结构过大")
            stack.extend((child, depth + 1) for child in row)
    if not isinstance(value, dict) or value.get("error"):
        raise ValueError("来源未提供有效条目，可能不可用或需要授权")
    return value


def _flag(value):
    if type(value) is bool:
        return value
    if type(value) is int and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        lowered = value.casefold().strip()
        if lowered in ("true", "1", "yes"):
            return True
        if lowered in ("false", "0", "no", ""):
            return False
    return None


def _page(cursor):
    if cursor == "" and isinstance(cursor, str):
        return 1
    if not isinstance(cursor, str) or not re.fullmatch(r"[1-9][0-9]{0,3}", cursor):
        raise ValueError("Archive翻页编号无效")
    return int(cursor)


def _size(value):
    if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 14:
        value = int(value)
    return value if type(value) is int and 0 <= value <= 10 * 1024 ** 4 else None


def _file_format(filename):
    lower = filename.casefold()
    for suffix in ("kepub.epub", "epub", "pdf", "azw3", "mobi", "txt", "rtf", "fb2", "djvu", "djv",
                   "acsm", "lcpl", "lcpdf"):
        if lower.endswith("." + suffix):
            return _FORMATS[suffix]
    return None


def _format_conflict(label, format_name):
    label = _text(label, 256).casefold()
    if not label:
        return False
    declared = ""
    if "pdf" in label:
        declared = "pdf"
    elif "epub" in label:
        declared = "epub"
    elif any(word in label for word in ("mobi", "kindle", "azw")):
        declared = "kindle"
    elif "djvutxt" in label or label in ("text", "full text", "txt"):
        declared = "txt"
    elif "djvu" in label:
        declared = "djvu"
    elif "rich text" in label or label == "rtf":
        declared = "rtf"
    elif "fictionbook" in label or label == "fb2":
        declared = "fb2"
    elif any(word in label for word in ("metadata", "jpeg", "jpg", "jp2", "png", "gif", "tiff", "thumbnail",
                                       "item tile", "audio", "video", "mp3", "mpeg", "flac", "vorbis",
                                       "torrent", "html", "zip", "tar")):
        declared = "non-book"
    expected = {"kepub.epub": "epub", "azw3": "kindle", "mobi": "kindle"}.get(format_name, format_name)
    return bool(declared and declared != expected)


def _filename(value):
    if (not isinstance(value, str) or not value or len(value.encode("utf-8")) > 2048
            or value.startswith("/") or "\\" in value or any(ord(char) < 32 or ord(char) == 127 for char in value)
            or any(part in ("", ".", "..") for part in value.split("/"))):
        return ""
    return value


class ArchiveBooksProvider:
    """Public metadata and real per-file links, with explicit access-state checks."""

    def __init__(self, fetch=None, *, retry_transient: bool | None = None):
        self._custom_fetch = fetch is not None
        self._fetch = fetch or fetch_document
        self._retry_transient = (
            (not self._custom_fetch and not bool(os.environ.get("PYTEST_CURRENT_TEST")))
            if retry_transient is None
            else bool(retry_transient)
        )
        self.info = ProviderInfo("archive_books", "Internet Archive · 电子书", "ebooks", homepage=_IA_ORIGIN,
                                 description="排除目录明确受限条目并核对实际格式；借阅、私密、保护及未就绪文件不冒公开下载。")

    def search(self, query, *, cursor="", limit=25, cancel=None, timeout=25, proxy=None):
        query, limit, page = _query(query), _limit(limit), _page(cursor)
        _check(cancel)
        # Quote user input as a literal expression; it must not replace the texts constraint.
        escaped = query.replace("\\", "\\\\").replace('"', '\\"')
        expression = ("mediatype:texts AND NOT access-restricted-item:true "
                      "AND NOT collection:(inlibrary OR printdisabled OR books_to_borrow) "
                      "AND (format:(EPUB) OR format:(PDF) OR format:(DjVu))")
        if query:
            expression += (f' AND (title:("{escaped}") OR creator:("{escaped}") '
                           f'OR identifier:("{escaped}") OR isbn:("{escaped}"))')
        args = [("q", expression), ("output", "json"), ("rows", str(limit)), ("page", str(page))]
        fields = ("identifier", "title", "creator", "date", "language", "isbn", "licenseurl", "rights")
        args.extend(("fl[]", field) for field in fields)
        eff_timeout = min(float(timeout), _FEDERATED_EBOOK_TIMEOUT_CAP_S) if self._retry_transient else timeout
        target_url = _IA_ORIGIN + "/advancedsearch.php?" + urlencode(args)
        body, _, mime = _run_with_transient_retry(
            lambda: _get(
                self._fetch,
                target_url,
                host="archive.org",
                cancel=cancel,
                timeout=eff_timeout,
                proxy=proxy,
            ),
            enabled=self._retry_transient,
            cancel=cancel,
        )
        document = _json_document(body, mime)
        response = document.get("response")
        if not isinstance(response, dict) or not isinstance(response.get("docs"), list):
            raise ValueError("Archive搜索结果结构无效")
        docs, rows, seen = response["docs"], [], set()
        warnings = ["已排除目录中明确标为受限的条目；所选文件仍须核对私密、借阅和保护状态。"]
        for doc in docs[:limit]:
            _check(cancel)
            if (not isinstance(doc, dict) or not isinstance(doc.get("identifier"), str)
                    or not _IA_ID.fullmatch(doc["identifier"])):
                warnings.append("已忽略无效条目。")
                continue
            identifier = doc["identifier"]
            if identifier in seen:
                continue
            seen.add(identifier)
            rights, license_url = _text(doc.get("rights"), 1024), _text(doc.get("licenseurl"), 1024)
            rows.append(CatalogItem(self.info.id, identifier, "ebooks", _text(doc.get("title")) or identifier,
                                    creators=_texts(doc.get("creator")), year=_text(doc.get("date"), 64),
                                    language=_text(doc.get("language"), 64), isbn=_text(doc.get("isbn"), 128),
                                    source_url=_IA_ORIGIN + "/details/" + identifier,
                                    artwork_url=_IA_ORIGIN + "/services/img/" + identifier,
                                    description=("权利声明：" + rights) if rights else "",
                                    license=license_url or rights, evidence=("archive:advancedsearch-json",)))
        total = response.get("numFound")
        next_cursor = str(page + 1) if type(total) is int and total > page * limit and page < 9999 else ""
        if len(docs) > limit:
            warnings.append("来源返回超出本页数量，已截断。")
        return SearchPage(self.info.id, items=tuple(rows), next_cursor=next_cursor,
                          warnings=tuple(dict.fromkeys(warnings)), truncated=len(docs) > limit)

    def detail(self, item, *, cancel=None, timeout=25, proxy=None):
        _owned(item, self.info.id)
        if not _IA_ID.fullmatch(item.item_id):
            raise ValueError("Archive作品编号无效")
        eff_timeout = min(float(timeout), _FEDERATED_EBOOK_TIMEOUT_CAP_S) if self._retry_transient else timeout
        target_url = _IA_ORIGIN + "/metadata/" + item.item_id
        body, _, mime = _run_with_transient_retry(
            lambda: _get(
                self._fetch,
                target_url,
                host="archive.org",
                cancel=cancel,
                timeout=eff_timeout,
                proxy=proxy,
            ),
            enabled=self._retry_transient,
            cancel=cancel,
        )
        document = _json_document(body, mime)
        metadata, files = document.get("metadata"), document.get("files")
        if not isinstance(metadata, dict) or not isinstance(files, list) or len(files) > MAX_FILES:
            raise ValueError("Archive文件元数据无效或过大")
        if "identifier" in metadata and metadata["identifier"] != item.item_id:
            raise ValueError("Archive返回作品编号与所选作品不一致")
        if "identifier" in document and document["identifier"] != item.item_id:
            raise ValueError("Archive返回作品编号与所选作品不一致")
        if "is_dark" in document and _flag(document["is_dark"]) is not False:
            return _status(item, "来源标记条目不可用或访问状态未知。")
        if "is_collection" in document and _flag(document["is_collection"]) is not False:
            return _status(item, "这是集合或集合状态未知，不是已选电子书文件。")
        if "nodownload" in document and _flag(document["nodownload"]) is not False:
            return _status(item, "来源标记文件尚未就绪或下载状态未知。")
        restricted, uncertain = False, False
        for key in ("access-restricted-item", "access-restricted"):
            if key in metadata:
                flag = _flag(metadata[key])
                restricted |= flag is True
                uncertain |= flag is None
        # These source collection labels are access hints, not a worldwide-rights verdict.
        collections = set(_texts(metadata.get("collection"), 64))
        lending_names = {"inlibrary", "printdisabled", "books_to_borrow", "internetarchivebooks"}
        lending_collection = bool(collections & lending_names)
        rights, license_url = _text(metadata.get("rights"), 1024), _text(metadata.get("licenseurl"), 1024)
        rows = []
        for file in files:
            _check(cancel)
            if not isinstance(file, dict) or not (filename := _filename(file.get("name"))):
                continue
            format_info = _file_format(filename)
            if format_info is None:
                continue
            format_name, mime = format_info
            source = _text(file.get("source"), 64).casefold()
            if source == "metadata":
                continue
            private = _flag(file["private"]) if "private" in file else False
            preview = _flag(file["preview"]) if "preview" in file else False
            protected = (format_name in ("acsm", "lcpl", "lcpdf")
                         or any(word in _text(file.get("format"), 256).casefold()
                                for word in ("encrypted", "drm", "adobe content server", "lcp protected")))
            availability = "public"
            note = "文件访问仍由实际传输核验；空许可字段不代表公版。"
            if protected:
                availability, note = "protected", "来源格式提示受保护内容，不能直接保存。"
            elif restricted or private is True:
                availability, note = "needs_auth", "来源提示访问限制或借阅／私密文件，需在网站确认授权。"
            elif uncertain or private is None or preview is None:
                availability, note = "unavailable", "来源访问／预览标记不明确，未当作完整公开文件。"
            elif _format_conflict(file.get("format"), format_name):
                availability, note = "unavailable", "来源格式说明与文件名不一致，未当作公开电子书文件。"
            elif preview is True or re.search(r"(?:^|[_ .-])(preview|sample)(?:[_ .-]|$)", filename, re.I):
                availability, note = "preview", "来源标记或文件名提示预览／样本，不是已验证完整书籍。"
            if rights:
                note += " 权利声明：" + rights
            if lending_collection:
                note += " 来源集合含借阅内容；组属本身不是该文件需要登录的证明。"
            stable = hashlib.sha256(filename.encode("utf-8")).hexdigest()[:24]
            rows.append(DownloadOption(self.info.id, item.item_id, stable, title=filename,
                                       url=_IA_ORIGIN + "/download/" + item.item_id + "/" + quote(filename, safe="/"),
                                       format=format_name, mime=mime, size_bytes=_size(file.get("size")),
                                       availability=availability, source_url=_IA_ORIGIN + "/details/" + item.item_id,
                                       license=license_url or rights, is_original=source == "original", drm=protected,
                                       evidence=("archive:item-file-metadata",
                                                 "archive:file-source:" + (source or "unknown")),
                                       note=note))
        return tuple(rows) or _status(item, "该条目当前没有已识别的电子书文件，未猜测下载地址。")
