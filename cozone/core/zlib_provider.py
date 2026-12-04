"""Bounded anonymous metadata for the user-supplied Z-Library reference.

The supplied mx landing page was observed redirecting searches to id. That is
not independent operator verification. This adapter never logs in, runs page
scripts, carries credentials, or turns an account/detail page into a file URL.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
from html.parser import HTMLParser
import ipaddress
import math
import posixpath
import re
from urllib.parse import parse_qs, quote, unquote, urlencode, urljoin, urlsplit, urlunsplit

from .aggregation_models import CatalogItem, DownloadOption, ProviderInfo, SearchPage
from .media_transport import MediaCancelled, MediaTransportError, fetch_metadata

ORIGIN = "https://z-lib.id"
MAX_BODY_BYTES = 1_048_576
MAX_NODES = 16_000
MAX_DEPTH = 64
MAX_PAGE = 1_000
MAX_ITEMS = 50
_ITEM_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,199}\Z")
_VOID = frozenset(("area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param",
                   "source", "track", "wbr"))
_IGNORED = frozenset(("script", "style", "noscript", "template"))
_FORMATS = {
    "epub": "application/epub+zip", "pdf": "application/pdf", "mobi": "application/x-mobipocket-ebook",
    "azw": "application/vnd.amazon.ebook", "azw3": "application/vnd.amazon.ebook",
    "fb2": "application/x-fictionbook+xml",
    "djvu": "image/vnd.djvu", "txt": "text/plain", "rtf": "application/rtf", "kepub.epub": "application/epub+zip",
}
_MIME_FORMATS = {value: key for key, value in _FORMATS.items() if key not in ("azw", "mobi", "kepub.epub")}
_MIME_FORMATS["application/epub+zip"] = "epub"


def _text(value: str, limit: int = 1024) -> str:
    text = " ".join(re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", " ", value).split())
    return text.encode("utf-8", errors="replace")[:limit].decode("utf-8", errors="ignore")


def _check(cancel) -> None:
    if cancel is not None and cancel():
        raise MediaCancelled("电子书检索已取消")


def _timeout(value) -> float:
    if (isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value)
            or not 0 < value <= 120):
        raise ValueError("电子书请求时限无效")
    return float(value)


def _url(value: str, *, base: str = ORIGIN, same_origin: bool = False) -> str:
    """Pure syntax/public-literal checks; production transport also pins DNS."""
    if (not isinstance(value, str) or not value or len(value.encode("utf-8", errors="replace")) > 8192
            or any(ord(char) <= 32 or ord(char) == 127 for char in value) or "\\" in value):
        raise ValueError("电子书链接无效")
    joined = urljoin(base, value)
    try:
        parts = urlsplit(joined)
        port = parts.port
    except ValueError:
        raise ValueError("电子书链接无效") from None
    if (parts.scheme != "https" or not parts.hostname or parts.username is not None or parts.password is not None
            or port not in (None, 443) or "%" in parts.hostname):
        raise ValueError("电子书链接必须为不含凭据的HTTPS地址")
    host = parts.hostname.lower()
    if host.endswith("."):
        raise ValueError("电子书链接主机名无效")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        if host == "localhost" or "." not in host or host.endswith((".localhost", ".local", ".internal", ".lan")):
            raise ValueError("电子书链接不是公开地址") from None
    else:
        if (not address.is_global or address.is_multicast or address.is_reserved or address.is_loopback
                or address.is_link_local or address.is_unspecified):
            raise ValueError("电子书链接不是公开地址")
    if same_origin and host != "z-lib.id":
        raise ValueError("电子书页面来源与已观察的站点不一致")
    netloc = "[" + host + "]" if ":" in host else host
    return urlunsplit(("https", netloc, parts.path or "/", parts.query, ""))


def _book_url(item_id: str) -> str:
    if not isinstance(item_id, str) or not _ITEM_ID.fullmatch(item_id):
        raise ValueError("电子书作品标识无效")
    return ORIGIN + "/book/" + quote(item_id, safe="")


@dataclass
class _Node:
    tag: str
    attrs: dict[str, str] = field(default_factory=dict)
    children: list = field(default_factory=list)

    def classes(self) -> set[str]:
        return set(self.attrs.get("class", "").split())

    def nodes(self):
        stack = [self]
        while stack:
            node = stack.pop()
            yield node
            stack.extend(child for child in reversed(node.children) if isinstance(child, _Node))

    def text(self, limit: int = 1024) -> str:
        values, size = [], 0
        stack = list(reversed(self.children))
        while stack and size < limit * 2:
            child = stack.pop()
            if isinstance(child, str):
                values.append(child[:limit * 2 - size])
                size += len(values[-1])
            else:
                stack.extend(reversed(child.children))
        return _text(" ".join(values), limit)


class _Document(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = _Node("root")
        self.stack = [self.root]
        self.count = 0
        self.ignored = []

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if self.ignored:
            if tag in _IGNORED:
                self.ignored.append(tag)
            return
        if tag in _IGNORED:
            self.ignored.append(tag)
            return
        self.count += 1
        if self.count > MAX_NODES or len(self.stack) >= MAX_DEPTH:
            raise ValueError("电子书页面结构超过处理上限")
        node = _Node(tag, {str(key).lower(): str(value or "")[:8192] for key, value in attrs[:64]})
        self.stack[-1].children.append(node)
        if tag not in _VOID:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if self.ignored:
            if tag == self.ignored[-1]:
                self.ignored.pop()
            return
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                break

    def handle_data(self, data):
        if not self.ignored and data:
            self.stack[-1].children.append(data[:MAX_BODY_BYTES])


def _document(raw: bytes) -> _Node:
    if not isinstance(raw, bytes) or len(raw) > MAX_BODY_BYTES:
        raise ValueError("电子书页面内容超过处理上限或类型无效")
    # HTMLParser never resolves XML entities; reject declarations as an extra
    # boundary rather than accepting a changed XML-style provider contract.
    if b"<!ENTITY" in raw.upper():
        raise ValueError("电子书页面包含不支持的实体声明")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeError:
        raise ValueError("电子书页面不是有效UTF-8") from None
    if not re.search(r"<\s*(?:!doctype\s+html|html|div|table|h[1-6]|body)\b", text, re.I):
        raise ValueError("电子书接口没有返回HTML书目信息")
    parser = _Document()
    parser.feed(text)
    parser.close()
    return parser.root


def _first(node: _Node, predicate):
    return next((entry for entry in node.nodes() if predicate(entry)), None)


def _property(node: _Node, key: str) -> str:
    block = _first(node, lambda entry: "bookProperty" in entry.classes() and key in entry.classes())
    if block is None:
        return ""
    value = _first(block, lambda entry: "property_value" in entry.classes())
    return value.text() if value is not None else ""


def _format(value: str) -> str:
    value = _text(value, 160).lower()
    for token in re.findall(r"[a-z0-9]+(?:\.[a-z0-9]+)*", value):
        if token in _FORMATS:
            return token
    return ""


def _size(value: str) -> int | None:
    match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*(B|KB|MB|GB|KiB|MiB|GiB)\s*", value, re.I)
    if not match:
        return None
    if len(match[1].replace(".", "")) > 18:
        return None
    unit = match[2].lower()
    power = {"b": 0, "kb": 1, "mb": 2, "gb": 3, "kib": 1, "mib": 2, "gib": 3}[unit]
    amount = float(match[1])
    if not math.isfinite(amount):
        return None
    size = int(amount * ((1024 if "i" in unit else 1000) ** power))
    return size if 0 < size <= 1_099_511_627_776 else None


def _suffix_format(url: str) -> str:
    path = urlsplit(url).path.lower()
    return next((ext for ext in sorted(_FORMATS, key=len, reverse=True) if path.endswith("." + ext)), "")


def _decoded_path(url: str) -> str:
    path = urlsplit(url).path
    for _ in range(3):
        decoded = unquote(path)
        if decoded == path:
            break
        path = decoded
    if "\\" in path or any(ord(char) < 32 or ord(char) == 127 for char in path):
        raise ValueError("电子书文件路径无效")
    return posixpath.normpath("/" + path.lstrip("/")).lower()


class ZLibraryProvider:
    """Observed mx/id public metadata only; no account or operator assumptions."""

    def __init__(self, fetch=None):
        self._fetch = fetch if fetch is not None else fetch_metadata
        self.info = ProviderInfo(
            id="zlibrary", name="Z-Library（用户指定站点）", kind="ebooks", homepage="https://z-lib.mx/",
            description="搜索实际使用z-lib.id；站点身份未独立确认。匿名仅书目/详情；登录本人账号后可下载已授权条目。",
            supports_search=True, enabled=True,
        )

    def _session(self):
        from . import zlib_account

        account = zlib_account.active_account()
        return account if account is not None and account.logged_in else None

    def _page(self, url, *, cancel, timeout, proxy, referer="", account=None,
              endpoint="", params=None) -> _Node:
        _check(cancel)
        url = _url(url, same_origin=True)
        if account is not None:
            response = account.fetch(endpoint, params, cancel=cancel, timeout=timeout, proxy=proxy)
        else:
            response = self._fetch(url, cancel=cancel, timeout=_timeout(timeout), proxy=proxy,
                                   max_bytes=MAX_BODY_BYTES, referer=referer)
        _check(cancel)
        final = _url(response.url, same_origin=True)
        expected, actual = urlsplit(url), urlsplit(final)
        if actual.path != expected.path or actual.query != expected.query:
            raise MediaTransportError("电子书页面被重定向到其他入口，未继续解析")
        content_type = str(response.content_type or "").partition(";")[0].strip().lower()
        if content_type not in ("text/html", "application/xhtml+xml"):
            raise MediaTransportError("电子书接口没有返回HTML书目信息")
        return _document(response.body)

    def search(self, query, *, cursor="", limit=25, cancel=None, timeout=25, proxy=None) -> SearchPage:
        _check(cancel)
        if not isinstance(query, str) or len(query) > 256:
            raise ValueError("请输入不超过256字的书名、作者或ISBN")
        query = _text(query, 1024)
        if type(limit) is not int or not 1 <= limit <= MAX_ITEMS:
            raise ValueError("电子书单页条数无效")
        if not isinstance(cursor, str) or len(cursor) > 4 or (cursor and (not cursor.isascii() or not cursor.isdecimal()
                                                      or not 1 <= int(cursor) <= MAX_PAGE)):
            raise ValueError("电子书分页标识无效")
        if not query:
            return SearchPage(self.info.id, warnings=("请输入书名、作者或ISBN。",))
        if len(query) < 3:
            # Observed site behaviour: shorter queries are redirected to the
            # homepage instead of searched. Mirror the rule with a usable hint.
            return SearchPage(self.info.id, warnings=(
                "Z-Library 要求搜索词至少 3 个字符，请补充完整书名或作者（如「三体 刘慈欣」）。",))
        page = int(cursor or "1")
        params = {"q": query}
        if page != 1:
            params["page"] = str(page)
        url = ORIGIN + "/s?" + urlencode(params)
        doc = self._page(url, cancel=cancel, timeout=timeout, proxy=proxy, account=self._session(),
                         endpoint="search", params={"q": query, "page": page})
        box = _first(doc, lambda entry: entry.attrs.get("id") == "searchResultBox")
        if box is None:
            return SearchPage(self.info.id, warnings=("站点未返回可识别的书目结果，可能需要验证或页面结构已改变。",))
        rows = [entry for entry in box.nodes() if "bookRow" in entry.classes()]
        items, seen = [], set()
        for row in rows:
            _check(cancel)
            heading = _first(row, lambda entry: entry.tag in ("h2", "h3") and entry.attrs.get("itemprop") == "name")
            anchor = _first(heading or row, lambda entry: entry.tag == "a" and "/book/" in entry.attrs.get("href", ""))
            if anchor is None:
                continue
            try:
                source = _url(anchor.attrs.get("href", ""), same_origin=True)
            except ValueError:
                continue
            parts = urlsplit(source)
            item_id = parts.path.removeprefix("/book/")
            if parts.path != "/book/" + item_id or parts.query or not _ITEM_ID.fullmatch(item_id) or item_id in seen:
                continue
            title = (heading or anchor).text()
            if not title:
                continue
            authors = _first(row, lambda entry: "authors" in entry.classes())
            creators = tuple(dict.fromkeys(entry.text(256) for entry in authors.nodes()
                                          if entry.tag == "a" and entry.text(256)))[:16] if authors else ()
            if not creators and authors is not None and authors.text(256):
                creators = (authors.text(256),)
            isbn_node = _first(row, lambda entry: bool(entry.attrs.get("data-isbn")))
            image = _first(row, lambda entry: entry.tag == "img")
            artwork = ""
            if image is not None:
                try:
                    artwork = _url(image.attrs.get("data-src") or image.attrs.get("src", ""))
                except ValueError:
                    pass
            format_ = _format(_property(row, "property__file"))
            seen.add(item_id)
            items.append(CatalogItem(
                provider_id=self.info.id, item_id=item_id, kind="ebooks", title=title, creators=creators,
                year=_text(_property(row, "property_year"), 32),
                language=_text(_property(row, "property_language"), 64),
                isbn=_text(isbn_node.attrs["data-isbn"], 64) if isbn_node is not None else "",
                source_url=_book_url(item_id), artwork_url=artwork, formats=(format_,) if format_ else (),
                evidence=("anonymous_https_bookRow_metadata", "source_identity_unverified"),
            ))
            if len(items) >= limit:
                break
        next_page = ""
        for anchor in doc.nodes():
            if anchor.tag != "a" or "next" not in anchor.attrs.get("rel", "").split():
                continue
            try:
                next_url = urlsplit(_url(anchor.attrs.get("href", ""), base=url, same_origin=True))
                values = parse_qs(next_url.query, max_num_fields=16)
            except ValueError:
                continue
            wanted = str(page + 1)
            if (next_url.path == "/s" and values.get("q") == [query] and values.get("page") == [wanted]
                    and set(values) <= {"q", "page"} and page < MAX_PAGE):
                next_page = wanted
                break
        warnings = ("用户指定站点身份未独立确认；搜索结果不代表可匿名下载。",)
        if len(rows) > limit:
            warnings += ("来源单页结果超过显示上限；本页部分条目未显示，下一页按来源分页。",)
        return SearchPage(
            self.info.id, items=tuple(items), next_cursor=next_page,
            warnings=warnings, truncated=len(rows) > limit,
        )

    def detail(self, item: CatalogItem, *, cancel=None, timeout=25, proxy=None) -> tuple[DownloadOption, ...]:
        _check(cancel)
        if (not isinstance(item, CatalogItem) or item.provider_id != self.info.id or item.kind != "ebooks"
                or item.redacted):
            raise ValueError("电子书条目不属于此来源")
        source = _book_url(item.item_id)
        if item.source_url and _url(item.source_url, same_origin=True) != source:
            raise ValueError("电子书作品与来源地址不一致")
        account = self._session()
        doc = self._page(source, cancel=cancel, timeout=timeout, proxy=proxy, referer=ORIGIN,
                         account=account, endpoint="detail", params={"id": item.item_id})
        acq_evidence = ("authenticated_https_detail_acquisition_anchor" if account is not None
                        else "anonymous_https_detail_acquisition_anchor")
        # The document's own title must identify a detail page, not a general
        # login/captcha landing returned with HTTP200.
        heading = _first(doc, lambda entry: entry.tag == "h1" and entry.attrs.get("itemprop") == "name")
        detail_title = heading.text() if heading is not None else ""
        if not detail_title:
            return (DownloadOption(
                provider_id=self.info.id, item_id=item.item_id, option_id="unavailable", title=item.title,
                availability="unavailable", source_url=source,
                evidence=("no_recognizable_book_detail", "source_identity_unverified"),
                note="页面未返回可识别的书目详情，可能需要验证或页面结构已改变。",
            ),)
        format_ = _format(_property(doc, "property__file") or _property(doc, "property_file"))
        if not format_ and item.formats:
            # The anonymous detail page may comment out its file block; the
            # format already observed in this site's search row is the honest
            # fallback, not an invented value.
            format_ = _format(item.formats[0])
        size = _size(_property(doc, "property_filesize") or _property(doc, "property_size"))
        protection = _property(doc, "property_protection") or _property(doc, "property_drm")
        options, seen, auth_required = [], set(), False
        for anchor in doc.nodes():
            _check(cancel)
            if anchor.tag != "a":
                continue
            classes = anchor.classes()
            if not (classes & {"dlButton", "downloadButton"} or "download" in anchor.attrs):
                continue
            if anchor.attrs.get("data-book_id", item.item_id) != item.item_id:
                continue
            href = anchor.attrs.get("href", "")
            try:
                target = _url(href, base=source)
            except ValueError:
                continue
            parsed = urlsplit(target)
            try:
                path = _decoded_path(target)
            except ValueError:
                continue
            first_segment = path.split("/", 2)[1].partition(";")[0]
            label = anchor.text(256)
            if (first_segment in ("login", "register", "signin", "sign-in", "auth", "account", "session")
                    or re.match(r"(?:log\s*in|sign\s*in)(?:\b|$)|(?:登录|登陆|授权)", label, re.I)):
                auth_required = True
                continue
            # A book detail, arbitrary page, or unknown download format is not
            # an acquisition. An actual file response is checked again later.
            if path.startswith("/book/") or path == "/s" or path in ("/", "/faq"):
                continue
            advertised_type = anchor.attrs.get("type", "").partition(";")[0].lower().strip()
            allowed_types = set(_FORMATS.values()) | {"application/octet-stream", "application/force-download"}
            if advertised_type and advertised_type not in allowed_types:
                continue
            filename = anchor.attrs.get("download", "")
            actual_format = (_suffix_format(target) or _suffix_format("https://filename.invalid/" + filename)
                             or _MIME_FORMATS.get(advertised_type, "") or format_)
            if not actual_format:
                continue
            drm = bool(protection and protection.lower() not in ("none", "no", "no drm", "drm-free", "无", "无drm"))
            drm = drm or anchor.attrs.get("data-drm", "").lower() in ("1", "true", "yes")
            preview = bool({value.lower() for value in classes} & {"preview", "sample"})
            preview = preview or bool(re.search(r"\b(?:preview|sample)\b|试读|预览", label, re.I))
            preview = preview or any(anchor.attrs.get(key, "").lower() in ("true", "1", "yes")
                                     for key in ("data-preview", "data-sample"))
            availability = "protected" if drm else "preview" if preview else "public"
            identity = actual_format + ":" + urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))
            option_id = actual_format + "-" + hashlib.sha256(identity.encode()).hexdigest()[:16]
            if option_id in seen:
                continue
            seen.add(option_id)
            options.append(DownloadOption(
                provider_id=self.info.id, item_id=item.item_id, option_id=option_id,
                title=detail_title, url=target if availability in ("public", "preview") else "",
                format=actual_format, mime=advertised_type or _FORMATS[actual_format], size_bytes=size,
                availability=availability, source_url=source, drm=drm,
                evidence=(acq_evidence, "source_identity_unverified"),
                note="来源声明文件入口；实际文件类型和内容在保存时验证。" if not drm else "站点标记为受保护内容。",
            ))
            if len(options) >= MAX_ITEMS:
                break
        if auth_required:
            options.append(DownloadOption(
                provider_id=self.info.id, item_id=item.item_id,
                option_id="authorization" + ("-" + format_ if format_ else ""),
                title=detail_title, format=format_, mime=_FORMATS.get(format_, ""), size_bytes=size,
                availability="needs_auth", source_url=source,
                evidence=("detail_download_anchor_points_to_login", "source_identity_unverified"),
                note="该版本需要在站点登录或授权；本软件未登录，也未取得文件地址。"
                     + ("" if account is not None else "可在电子书页「Z-Library 账号」登录后重试。"),
            ))
        if not options:
            note = "未发现可验证的公开文件地址，可能需要授权或页面结构已改变。"
            evidence = ["no_anonymous_acquisition_observed", "source_identity_unverified"]
            if account is not None:
                # Logged in but the site still hides every download affordance:
                # distinguish an unconfirmed e-mail from a premium/quota gate.
                try:
                    status = account.account_status(cancel=cancel, timeout=20, proxy=proxy)
                except Exception:  # noqa: BLE001 - diagnosis must never break detail parsing
                    status = {}
                if status.get("email_verified") is False:
                    note = ("账号邮箱尚未验证，站点暂不开放下载。请在电子书页「Z-Library 账号」里"
                            "点击“重发验证邮件”，到邮箱完成验证后重试。")
                    evidence.append("account_email_unverified")
                elif status.get("is_premium") is False:
                    note = ("已登录，但该账号非高级会员，站点对本类书籍要求付费/升级后才开放下载。"
                            "本软件无法绕过站点授权；可改用免费来源（如 Internet Archive）或站点允许的免费额度。")
                    evidence.append("download_requires_premium")
                else:
                    note = ("已登录，但站点未提供该书下载入口（可能受配额/地区/书籍限制）。"
                            "可尝试其他版本或来源。")
                    evidence.append("download_gated_by_site")
            options.append(DownloadOption(
                provider_id=self.info.id, item_id=item.item_id, option_id="unavailable", title=detail_title,
                format=format_, mime=_FORMATS.get(format_, ""), size_bytes=size,
                availability="unavailable", source_url=source,
                evidence=tuple(evidence), note=note,
            ))
        return tuple(options)
