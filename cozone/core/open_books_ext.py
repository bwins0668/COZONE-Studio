"""Open academic & preprint ebook providers (DOAB & arXiv), bounded and anonymous.

Constructors and module imports perform zero network or filesystem activity.
Only explicit ``search()`` and ``detail()`` calls use ``fetch_document`` (or an
injected test fetcher), strictly enforcing HTTPS public endpoints, XML/JSON
bounds, and cancellation deadlines.
"""
from __future__ import annotations

from collections import OrderedDict
import hashlib
import ipaddress
import json
import math
import re
import threading
import time
from urllib.parse import quote, urlencode, urljoin, urlsplit, urlunsplit
import xml.etree.ElementTree as ET

from .aggregation_http import fetch_document
from .aggregation_models import CatalogItem, DownloadOption, ProviderInfo, SearchPage
from .media_transport import MediaCancelled

MAX_BODY = 4 * 1024 * 1024
MAX_ITEMS = 50
MAX_CACHE = 256
MAX_XML_NODES = 25000
MAX_XML_DEPTH = 32
MAX_JSON_NODES = 40000
MAX_JSON_DEPTH = 20

DOAB_ORIGIN = "https://directory.doabooks.org"
DOAB_SEARCH_URL = DOAB_ORIGIN + "/rest/search"
ARXIV_ORIGIN = "https://arxiv.org"
ARXIV_API_URL = "https://export.arxiv.org/api/query"

_ATOM = "http://www.w3.org/2005/Atom"
_OPENSEARCH = "http://a9.com/-/spec/opensearch/1.1/"
_ARXIV_NS = "http://arxiv.org/schemas/atom"
_PROVIDER_RE = re.compile(r"[a-z][a-z0-9_.-]{0,63}\Z")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_ARXIV_ID_RE = re.compile(
    r"^(?:[0-9]{4}\.[0-9]{4,5}(?:v[0-9]+)?|[a-z-]+(?:\.[A-Z]{2})?/[0-9]{7}(?:v[0-9]+)?)$"
)
_ARXIV_PREFIX_RE = re.compile(r"^(?:all|ti|au|abs|co|jr|cat|rn|id):", re.I)
_DOAB_SIMPLE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_DOAB_HANDLE_RE = re.compile(r"^[0-9]+(?:\.[0-9]+)*/[A-Za-z0-9_.-]{1,128}$")


def _check_cancel(cancel, message: str = "学术书目查询已取消") -> None:
    if cancel is not None and cancel():
        raise MediaCancelled(message)


def _text(value, limit: int = 2048) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = " ".join(value.replace("\x00", "").split())
    return cleaned[:limit]


def _validate_query(query: object) -> str:
    if not isinstance(query, str) or len(query.encode("utf-8")) > 1024 or _CONTROL_RE.search(query):
        raise ValueError("学术检索关键词无效或包含控制字符")
    return " ".join(query.split())


def _validate_limit(limit: object) -> int:
    if type(limit) is not int or not 1 <= limit <= MAX_ITEMS:
        raise ValueError("学术检索每页条数须为 1 至 50")
    return limit


def _deadline(timeout: object) -> float:
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or not 0 < timeout <= 120:
        raise ValueError("学术检索超时预算无效")
    return time.monotonic() + float(timeout)


def _public_https_url(raw: object, *, allowed_hosts: frozenset[str] | None = None) -> str:
    if not isinstance(raw, str):
        return ""
    url = raw.strip()
    if not url or len(url) > 2048 or "\\" in url or any(ord(ch) < 33 or ord(ch) == 127 for ch in url):
        return ""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return ""
    host = (parts.hostname or "").rstrip(".").lower()
    if (
        parts.scheme.lower() != "https"
        or not host
        or parts.username is not None
        or parts.password is not None
        or port not in (None, 443)
        or "%" in host
    ):
        return ""
    if allowed_hosts is not None and host not in allowed_hosts:
        return ""
    if host in ("localhost", "localhost.localdomain") or host.endswith((".localhost", ".local", ".internal", ".arpa")):
        return ""
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        labels = host.split(".")
        if len(labels) < 2 or all(lbl.isdigit() for lbl in labels):
            return ""
    else:
        mapped = getattr(addr, "ipv4_mapped", None)
        if not (mapped or addr).is_global:
            return ""
    return urlunsplit(("https", parts.netloc, parts.path or "/", parts.query, ""))


def _bounded_json_loads(raw: object) -> object:
    if not isinstance(raw, bytes) or not raw or len(raw) > MAX_BODY:
        raise ValueError("学术书目 JSON 响应为空或超出大小限制")
    try:
        data = json.loads(
            raw.decode("utf-8-sig"),
            parse_constant=lambda _: (_ for _ in ()).throw(ValueError("JSON 包含非有限数值")),
        )
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise ValueError("学术书目 JSON 无法解析") from exc
    stack = [(data, 0)]
    nodes = 0
    while stack:
        val, depth = stack.pop()
        nodes += 1
        if nodes > MAX_JSON_NODES or depth > MAX_JSON_DEPTH:
            raise ValueError("学术书目 JSON 超出解析预算")
        if isinstance(val, dict):
            if len(val) > 512:
                raise ValueError("学术书目 JSON 对象字段过多")
            stack.extend((v, depth + 1) for v in val.values())
        elif isinstance(val, list):
            if len(val) > 4096:
                raise ValueError("学术书目 JSON 数组过长")
            stack.extend((v, depth + 1) for v in val)
    return data


class _BoundedXmlTreeBuilder(ET.TreeBuilder):
    def __init__(self) -> None:
        super().__init__()
        self.depth = 0
        self.nodes = 0
        self.chars = 0

    def doctype(self, name, pubid, system):
        raise ValueError("XML 不接受 DOCTYPE 或实体声明")

    def start(self, tag, attrs):
        self.depth += 1
        self.nodes += 1
        if (
            self.depth > MAX_XML_DEPTH
            or self.nodes > MAX_XML_NODES
            or len(attrs) > 64
            or len(tag) > 512
        ):
            raise ValueError("XML 结构超出解析预算")
        return super().start(tag, attrs)

    def end(self, tag):
        res = super().end(tag)
        self.depth -= 1
        return res

    def data(self, data):
        self.chars += len(data)
        if self.chars > MAX_BODY:
            raise ValueError("XML 文本超出解析预算")
        return super().data(data)


def _bounded_xml_parse(raw: object) -> ET.Element:
    if isinstance(raw, str):
        raw_bytes = raw.encode("utf-8")
    elif isinstance(raw, bytes):
        raw_bytes = raw
    else:
        raise ValueError("XML 响应不是文本或字节")
    if not raw_bytes or len(raw_bytes) > MAX_BODY:
        raise ValueError("XML 响应为空或超出大小限制")
    try:
        return ET.fromstring(raw_bytes, parser=ET.XMLParser(target=_BoundedXmlTreeBuilder()))
    except (ET.ParseError, UnicodeError, RecursionError, ValueError) as exc:
        raise ValueError(f"XML 解析失败：{exc}") from exc


# ---------------------------------------------------------------------------
# 1. DOAB (Directory of Open Access Books) Provider
# ---------------------------------------------------------------------------
def _doab_metadata_map(row: dict) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    meta_list = row.get("metadata")
    if isinstance(meta_list, list):
        for entry in meta_list[:128]:
            if not isinstance(entry, dict):
                continue
            key = _text(entry.get("key"), 128).lower()
            val = _text(entry.get("value"), 4096)
            if key and val:
                out.setdefault(key, []).append(val)
    return out


def _doab_bitstream_format(mime_raw: object, name_raw: object) -> tuple[str, str] | None:
    mime = _text(mime_raw, 128).partition(";")[0].strip().lower()
    name = _text(name_raw, 512).lower()
    if mime == "application/pdf" or name.endswith(".pdf"):
        return "pdf", "application/pdf"
    if mime == "application/epub+zip" or name.endswith(".epub"):
        return "epub", "application/epub+zip"
    return None


def _doab_bitstream_url(bs: dict) -> str:
    for key in ("retrieveLink", "retrieve_link", "url", "download_url"):
        raw = bs.get(key)
        if not isinstance(raw, str) or not raw.strip():
            continue
        cand = raw.strip()
        if cand.startswith("/"):
            cand = urljoin(DOAB_ORIGIN + "/", cand)
        elif cand.startswith("rest/"):
            cand = urljoin(DOAB_ORIGIN + "/", cand)
        valid = _public_https_url(cand)
        if valid:
            return valid
    return ""


def _doab_size_bytes(raw: object) -> int | None:
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, str) and raw.isascii() and raw.isdecimal() and len(raw) <= 16:
        raw = int(raw)
    if type(raw) is int and 0 <= raw <= 10 * 1024**4:
        return raw
    return None


class DoabBooksProvider:
    """Directory of Open Access Books (DOAB) public REST API provider."""

    def __init__(self, fetch=None, *, provider_id: str = "doab_books", name: str = "DOAB 开放学术图书"):
        if not isinstance(provider_id, str) or not _PROVIDER_RE.fullmatch(provider_id):
            raise ValueError("DOAB 来源 ID 无效")
        if fetch is not None and not callable(fetch):
            raise ValueError("DOAB 元数据传输器无效")
        self._fetch = fetch or fetch_document
        self.info = ProviderInfo(
            id=provider_id,
            name=_text(name, 128) or "DOAB 开放学术图书",
            kind="ebooks",
            homepage=DOAB_ORIGIN + "/",
            description="DOAB 开放获取学术专著目录；仅列出声明为开放获取的 PDF / EPUB。",
        )
        self._lock = threading.RLock()
        self._cache: OrderedDict[str, tuple[str, tuple[DownloadOption, ...]]] = OrderedDict()

    def _get_json(self, url: str, *, cancel, deadline: float, proxy) -> object:
        _check_cancel(cancel, "DOAB 查询已取消")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("DOAB 查询超时")
        resp = self._fetch(url, cancel=cancel, timeout=remaining, max_bytes=MAX_BODY, proxy=proxy)
        _check_cancel(cancel, "DOAB 查询已取消")
        if time.monotonic() > deadline:
            raise TimeoutError("DOAB 查询超时")
        final_url = _public_https_url(getattr(resp, "url", url), allowed_hosts=frozenset({"directory.doabooks.org"}))
        if not final_url or getattr(resp, "body_truncated", False):
            raise ValueError("DOAB 返回了非预期来源或截断响应")
        status = getattr(resp, "status", 200)
        if status >= 400:
            raise ValueError(f"DOAB 接口返回 HTTP {status}")
        return _bounded_json_loads(getattr(resp, "body", b""))

    def _parse_item(self, row: dict) -> tuple[CatalogItem, tuple[DownloadOption, ...]] | None:
        if not isinstance(row, dict):
            return None
        meta = _doab_metadata_map(row)
        raw_uuid = _text(row.get("uuid"), 128)
        raw_id = str(row["id"]) if type(row.get("id")) is int and row["id"] > 0 else _text(row.get("id"), 128)
        handle = _text(row.get("handle"), 256)
        item_id = ""
        for cand in (raw_uuid, raw_id, handle):
            if cand and (_DOAB_SIMPLE_ID_RE.fullmatch(cand) or _DOAB_HANDLE_RE.fullmatch(cand)):
                item_id = cand
                break
        title = (
            _text(row.get("name"), 1024)
            or _text(row.get("title"), 1024)
            or (meta.get("dc.title") or [""])[0]
        )
        if not title:
            return None
        if not item_id:
            item_id = "doab-" + hashlib.sha256(title.encode("utf-8")).hexdigest()[:24]

        creators_list: list[str] = []
        for key in ("dc.contributor.author", "dc.creator"):
            creators_list.extend(meta.get(key, ()))
        if not creators_list and isinstance(row.get("authors"), list):
            creators_list.extend(_text(a, 256) for a in row["authors"][:16] if _text(a, 256))
        creators = tuple(dict.fromkeys(c for c in creators_list if c))[:32]

        issued = (meta.get("dc.date.issued") or [_text(row.get("year"), 32)])[0]
        year = issued[:4] if re.match(r"^\d{4}(?:-|$)", issued) else ""
        language = (meta.get("dc.language.iso") or meta.get("dc.language") or [_text(row.get("language"), 64)])[0]
        isbn = (meta.get("dc.identifier.isbn") or [_text(row.get("isbn"), 64)])[0]
        description = (meta.get("dc.description.abstract") or [_text(row.get("description"), 4096)])[0]
        license_text = (meta.get("dc.rights") or meta.get("dc.rights.uri") or [_text(row.get("license"), 512)])[0]

        source_url = ""
        if handle and _DOAB_HANDLE_RE.fullmatch(handle):
            source_url = f"{DOAB_ORIGIN}/handle/{handle}"
        if not source_url:
            for uri in meta.get("dc.identifier.uri", ()):
                source_url = _public_https_url(uri)
                if source_url:
                    break
        if not source_url:
            source_url = DOAB_ORIGIN + "/"

        bitstreams = row.get("bitstreams")
        options: list[DownloadOption] = []
        seen_opt_urls: set[str] = set()
        if isinstance(bitstreams, list):
            for bs in bitstreams[:64]:
                if not isinstance(bs, dict):
                    continue
                bundle = _text(bs.get("bundleName") or bs.get("bundle_name"), 64).upper()
                if bundle and bundle not in ("ORIGINAL", "CONTENT"):
                    continue
                fmt_info = _doab_bitstream_format(bs.get("mimeType") or bs.get("mime"), bs.get("name"))
                if fmt_info is None:
                    continue
                dl_url = _doab_bitstream_url(bs)
                if not dl_url or dl_url in seen_opt_urls:
                    continue
                seen_opt_urls.add(dl_url)
                fmt, mime = fmt_info
                bs_name = _text(bs.get("name"), 256) or f"{title}.{fmt}"
                opt_id = "doab-" + hashlib.sha256(dl_url.encode("utf-8")).hexdigest()[:24]
                options.append(
                    DownloadOption(
                        provider_id=self.info.id,
                        item_id=item_id,
                        option_id=opt_id,
                        title=bs_name,
                        url=dl_url,
                        format=fmt,
                        mime=mime,
                        size_bytes=_doab_size_bytes(bs.get("sizeBytes") if bs.get("sizeBytes") is not None else bs.get("size")),
                        availability="public",
                        source_url=source_url,
                        license=license_text,
                        is_original=True,
                        evidence=("doab:rest-api", "doab:open-access-bitstream"),
                        note="DOAB 开放获取学术图书原文件；保存时仍会验证文件完整性。",
                    )
                )

        formats = tuple(dict.fromkeys(opt.format.upper() for opt in options if opt.format))
        item = CatalogItem(
            provider_id=self.info.id,
            item_id=item_id,
            kind="ebooks",
            title=title,
            creators=creators,
            year=year,
            language=language[:64],
            isbn=isbn[:64],
            source_url=source_url,
            description=description,
            license=license_text,
            formats=formats,
            evidence=("doab:rest-api",),
        )
        return item, tuple(options)

    def search(self, query: str, *, cursor: str = "", limit: int = 25, cancel=None, timeout: float = 25, proxy=None) -> SearchPage:
        query = _validate_query(query)
        limit = _validate_limit(limit)
        if not isinstance(cursor, str) or (cursor and not re.fullmatch(r"[0-9]{1,5}", cursor)):
            raise ValueError("DOAB 分页游标无效")
        offset = int(cursor) if cursor else 0
        if not query:
            return SearchPage(self.info.id, (), warnings=("请输入学术书名、作者或主题关键词。",))
        deadline = _deadline(timeout)
        url = DOAB_SEARCH_URL + "?" + urlencode(
            {"query": query, "expand": "metadata,bitstreams", "limit": limit, "offset": offset}
        )
        data = self._get_json(url, cancel=cancel, deadline=deadline, proxy=proxy)
        if isinstance(data, list):
            rows = data
            total = None
        elif isinstance(data, dict):
            rows = data.get("results") if isinstance(data.get("results"), list) else data.get("items")
            total = data.get("total") if type(data.get("total")) is int else data.get("count")
        else:
            raise ValueError("DOAB 搜索结果结构无效")
        if not isinstance(rows, list):
            raise ValueError("DOAB 搜索结果列表无效")

        items: list[CatalogItem] = []
        seen_ids: set[str] = set()
        for row in rows[:limit]:
            _check_cancel(cancel, "DOAB 查询已取消")
            parsed = self._parse_item(row)
            if parsed is None:
                continue
            item, opts = parsed
            if item.item_id in seen_ids:
                continue
            seen_ids.add(item.item_id)
            items.append(item)
            if opts:
                with self._lock:
                    self._cache[item.item_id] = (item.source_url, opts)
                    self._cache.move_to_end(item.item_id)
                    while len(self._cache) > MAX_CACHE:
                        self._cache.popitem(last=False)

        has_more = (type(total) is int and offset + len(rows) < total) or (total is None and len(rows) >= limit and len(items) > 0)
        next_cursor = str(offset + limit) if has_more and offset + limit <= 10000 else ""
        return SearchPage(
            provider_id=self.info.id,
            items=tuple(items),
            next_cursor=next_cursor,
            warnings=("DOAB 开放学术图书索引；仅提供公开授权的 PDF / EPUB 原文件。",),
            truncated=len(rows) > limit,
        )

    def detail(self, item: CatalogItem, *, cancel=None, timeout: float = 25, proxy=None) -> tuple[DownloadOption, ...]:
        if not isinstance(item, CatalogItem) or item.kind != "ebooks" or item.provider_id != self.info.id or item.redacted:
            raise ValueError("该作品不属于此 DOAB 学术书源")
        _check_cancel(cancel, "DOAB 详情读取已取消")
        with self._lock:
            cached = self._cache.get(item.item_id)
            if cached is not None and (not item.source_url or cached[0] == item.source_url):
                return cached[1]
        deadline = _deadline(timeout)
        if _DOAB_HANDLE_RE.fullmatch(item.item_id):
            detail_url = f"{DOAB_ORIGIN}/rest/handle/{item.item_id}?expand=metadata,bitstreams"
        elif _DOAB_SIMPLE_ID_RE.fullmatch(item.item_id):
            detail_url = f"{DOAB_ORIGIN}/rest/items/{quote(item.item_id, safe='')}?expand=metadata,bitstreams"
        else:
            raise ValueError("DOAB 作品标识无效")
        data = self._get_json(detail_url, cancel=cancel, deadline=deadline, proxy=proxy)
        if not isinstance(data, dict):
            raise ValueError("DOAB 作品详情结构无效")
        parsed = self._parse_item(data)
        if parsed is None or not parsed[1]:
            return (
                DownloadOption(
                    provider_id=self.info.id,
                    item_id=item.item_id,
                    option_id="unavailable",
                    title=item.title,
                    availability="unavailable",
                    source_url=item.source_url or DOAB_ORIGIN + "/",
                    note="DOAB 该条目当前未列出可匿名直接下载的 PDF / EPUB 文件。",
                ),
            )
        _, opts = parsed
        normalized = tuple(
            DownloadOption(
                provider_id=self.info.id,
                item_id=item.item_id,
                option_id=o.option_id,
                title=o.title,
                url=o.url,
                format=o.format,
                mime=o.mime,
                size_bytes=o.size_bytes,
                availability=o.availability,
                source_url=o.source_url,
                license=o.license,
                is_original=o.is_original,
                evidence=o.evidence,
                note=o.note,
            )
            for o in opts
        )
        with self._lock:
            self._cache[item.item_id] = (item.source_url, normalized)
            self._cache.move_to_end(item.item_id)
            while len(self._cache) > MAX_CACHE:
                self._cache.popitem(last=False)
        return normalized


# ---------------------------------------------------------------------------
# 2. arXiv Atom API Provider
# ---------------------------------------------------------------------------
def _extract_arxiv_id(raw: str) -> str:
    txt = (raw or "").strip()
    if txt.startswith(("http://arxiv.org/abs/", "https://arxiv.org/abs/")):
        txt = txt.split("/abs/", 1)[1]
    elif txt.startswith(("http://arxiv.org/pdf/", "https://arxiv.org/pdf/")):
        txt = txt.split("/pdf/", 1)[1]
    txt = txt.removesuffix(".pdf").strip("/")
    return txt if _ARXIV_ID_RE.fullmatch(txt) else ""


def _normalize_arxiv_url(raw: str, *, expected_prefix: str = "") -> str:
    txt = (raw or "").strip()
    if txt.startswith("http://arxiv.org/"):
        txt = "https://" + txt[7:]
    elif txt.startswith("http://export.arxiv.org/"):
        txt = "https://" + txt[7:]
    valid = _public_https_url(txt, allowed_hosts=frozenset({"arxiv.org", "export.arxiv.org"}))
    if not valid:
        return ""
    if expected_prefix and not urlsplit(valid).path.startswith(expected_prefix):
        return ""
    return valid


class ArxivBooksProvider:
    """arXiv Atom API open-access preprint & monograph PDF provider."""

    def __init__(self, fetch=None, *, provider_id: str = "arxiv_books", name: str = "arXiv 开放预印本"):
        if not isinstance(provider_id, str) or not _PROVIDER_RE.fullmatch(provider_id):
            raise ValueError("arXiv 来源 ID 无效")
        if fetch is not None and not callable(fetch):
            raise ValueError("arXiv 元数据传输器无效")
        self._fetch = fetch or fetch_document
        self.info = ProviderInfo(
            id=provider_id,
            name=_text(name, 128) or "arXiv 开放预印本",
            kind="ebooks",
            homepage=ARXIV_ORIGIN + "/",
            description="arXiv 开放获取科研论文与专著预印本；提供官方 PDF 下载。",
        )
        self._lock = threading.RLock()
        self._cache: OrderedDict[str, tuple[str, tuple[DownloadOption, ...]]] = OrderedDict()

    def _get_feed(self, url: str, *, cancel, deadline: float, proxy) -> ET.Element:
        _check_cancel(cancel, "arXiv 查询已取消")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("arXiv 查询超时")
        resp = self._fetch(url, cancel=cancel, timeout=remaining, max_bytes=MAX_BODY, proxy=proxy)
        _check_cancel(cancel, "arXiv 查询已取消")
        if time.monotonic() > deadline:
            raise TimeoutError("arXiv 查询超时")
        final_url = _public_https_url(getattr(resp, "url", url), allowed_hosts=frozenset({"export.arxiv.org", "arxiv.org"}))
        if not final_url or getattr(resp, "body_truncated", False):
            raise ValueError("arXiv 返回了非预期来源或截断响应")
        status = getattr(resp, "status", 200)
        if status >= 400:
            raise ValueError(f"arXiv 接口返回 HTTP {status}")
        root = _bounded_xml_parse(getattr(resp, "body", b""))
        if root.tag != f"{{{_ATOM}}}feed":
            raise ValueError("arXiv 返回的不是有效 Atom Feed")
        return root

    def _parse_entry(self, entry: ET.Element) -> tuple[CatalogItem, tuple[DownloadOption, ...]] | None:
        id_node = entry.find(f"{{{_ATOM}}}id")
        raw_id = "".join(id_node.itertext()).strip() if id_node is not None else ""
        arxiv_id = _extract_arxiv_id(raw_id)
        if not arxiv_id:
            return None
        title_node = entry.find(f"{{{_ATOM}}}title")
        title = _text("".join(title_node.itertext()) if title_node is not None else "", 1024)
        if not title:
            return None
        summary_node = entry.find(f"{{{_ATOM}}}summary")
        summary = _text("".join(summary_node.itertext()) if summary_node is not None else "", 4096)
        pub_node = entry.find(f"{{{_ATOM}}}published")
        published = _text("".join(pub_node.itertext()) if pub_node is not None else "", 64)
        year = published[:4] if re.match(r"^\d{4}(?:-|$)", published) else ""

        creators: list[str] = []
        for author in entry.findall(f"{{{_ATOM}}}author")[:32]:
            name_node = author.find(f"{{{_ATOM}}}name")
            if name_node is not None:
                nm = _text("".join(name_node.itertext()), 256)
                if nm and nm not in creators:
                    creators.append(nm)

        abs_url = f"{ARXIV_ORIGIN}/abs/{arxiv_id}"
        pdf_url = ""
        for link in entry.findall(f"{{{_ATOM}}}link")[:16]:
            rel = (link.get("rel") or "").strip().lower()
            ltype = (link.get("type") or "").partition(";")[0].strip().lower()
            ltitle = (link.get("title") or "").strip().lower()
            href = (link.get("href") or "").strip()
            if ltitle == "pdf" or ltype == "application/pdf":
                cand = _normalize_arxiv_url(href, expected_prefix="/pdf/")
                if cand:
                    pdf_url = cand
                    break
            elif rel == "alternate" and href:
                cand_abs = _normalize_arxiv_url(href, expected_prefix="/abs/")
                if cand_abs:
                    abs_url = cand_abs
        if not pdf_url:
            pdf_url = f"{ARXIV_ORIGIN}/pdf/{arxiv_id}"

        doi_node = entry.find(f"{{{_ARXIV_NS}}}doi")
        doi = _text("".join(doi_node.itertext()) if doi_node is not None else "", 256)
        desc_parts = [summary] if summary else []
        if doi:
            desc_parts.append(f"DOI: {doi}")
        description = " · ".join(desc_parts)

        option = DownloadOption(
            provider_id=self.info.id,
            item_id=arxiv_id,
            option_id="arxiv-pdf-" + hashlib.sha256(pdf_url.encode("utf-8")).hexdigest()[:16],
            title=f"{title}.pdf",
            url=pdf_url,
            format="pdf",
            mime="application/pdf",
            availability="public",
            source_url=abs_url,
            license="arXiv Open Access (per-paper license on abstract page)",
            is_original=True,
            evidence=("arxiv:atom-api", "arxiv:official-pdf"),
            note="arXiv 官方开放获取 PDF；保存时由下载器核验完整 PDF 文件。",
        )
        item = CatalogItem(
            provider_id=self.info.id,
            item_id=arxiv_id,
            kind="ebooks",
            title=title,
            creators=tuple(creators),
            year=year,
            source_url=abs_url,
            description=description,
            license="arXiv Open Access",
            formats=("PDF",),
            evidence=("arxiv:atom-api",),
        )
        return item, (option,)

    def search(self, query: str, *, cursor: str = "", limit: int = 25, cancel=None, timeout: float = 25, proxy=None) -> SearchPage:
        query = _validate_query(query)
        limit = _validate_limit(limit)
        if not isinstance(cursor, str) or (cursor and not re.fullmatch(r"[0-9]{1,5}", cursor)):
            raise ValueError("arXiv 分页游标无效")
        start = int(cursor) if cursor else 0
        if not query:
            return SearchPage(self.info.id, (), warnings=("请输入 arXiv 论文标题、作者或关键词。",))
        deadline = _deadline(timeout)
        search_expr = query if _ARXIV_PREFIX_RE.match(query) else f"all:{query}"
        url = ARXIV_API_URL + "?" + urlencode({"search_query": search_expr, "start": start, "max_results": limit})
        root = self._get_feed(url, cancel=cancel, deadline=deadline, proxy=proxy)

        total_node = root.find(f"{{{_OPENSEARCH}}}totalResults")
        total_txt = "".join(total_node.itertext()).strip() if total_node is not None else ""
        total_results = int(total_txt) if total_txt.isascii() and total_txt.isdecimal() else None

        entries = root.findall(f"{{{_ATOM}}}entry")
        items: list[CatalogItem] = []
        seen_ids: set[str] = set()
        for entry in entries[:limit]:
            _check_cancel(cancel, "arXiv 查询已取消")
            parsed = self._parse_entry(entry)
            if parsed is None:
                continue
            item, opts = parsed
            if item.item_id in seen_ids:
                continue
            seen_ids.add(item.item_id)
            items.append(item)
            with self._lock:
                self._cache[item.item_id] = (item.source_url, opts)
                self._cache.move_to_end(item.item_id)
                while len(self._cache) > MAX_CACHE:
                    self._cache.popitem(last=False)

        next_cursor = ""
        if total_results is not None and start + len(entries) < total_results and start + len(entries) <= 10000:
            next_cursor = str(start + len(entries))
        return SearchPage(
            provider_id=self.info.id,
            items=tuple(items),
            next_cursor=next_cursor,
            warnings=("arXiv 官方 Atom 公开目录；PDF 地址经 HTTPS 规范化验证。",),
            truncated=len(entries) > limit,
        )

    def detail(self, item: CatalogItem, *, cancel=None, timeout: float = 25, proxy=None) -> tuple[DownloadOption, ...]:
        if not isinstance(item, CatalogItem) or item.kind != "ebooks" or item.provider_id != self.info.id or item.redacted:
            raise ValueError("该条目不属于此 arXiv 来源")
        arxiv_id = _extract_arxiv_id(item.item_id)
        if not arxiv_id:
            raise ValueError("arXiv 作品编号无效")
        _check_cancel(cancel, "arXiv 详情读取已取消")
        with self._lock:
            cached = self._cache.get(arxiv_id) or self._cache.get(item.item_id)
            if cached is not None:
                return tuple(
                    DownloadOption(
                        provider_id=o.provider_id,
                        item_id=item.item_id,
                        option_id=o.option_id,
                        title=o.title,
                        url=o.url,
                        format=o.format,
                        mime=o.mime,
                        size_bytes=o.size_bytes,
                        availability=o.availability,
                        source_url=o.source_url,
                        license=o.license,
                        is_original=o.is_original,
                        evidence=o.evidence,
                        note=o.note,
                    )
                    for o in cached[1]
                )
        deadline = _deadline(timeout)
        url = ARXIV_API_URL + "?" + urlencode({"id_list": arxiv_id})
        root = self._get_feed(url, cancel=cancel, deadline=deadline, proxy=proxy)
        entries = root.findall(f"{{{_ATOM}}}entry")
        for entry in entries[:4]:
            parsed = self._parse_entry(entry)
            if parsed is not None:
                _, opts = parsed
                with self._lock:
                    self._cache[arxiv_id] = (opts[0].source_url, opts)
                    self._cache.move_to_end(arxiv_id)
                    while len(self._cache) > MAX_CACHE:
                        self._cache.popitem(last=False)
                return tuple(
                    DownloadOption(
                        provider_id=o.provider_id,
                        item_id=item.item_id,
                        option_id=o.option_id,
                        title=o.title,
                        url=o.url,
                        format=o.format,
                        mime=o.mime,
                        size_bytes=o.size_bytes,
                        availability=o.availability,
                        source_url=o.source_url,
                        license=o.license,
                        is_original=o.is_original,
                        evidence=o.evidence,
                        note=o.note,
                    )
                    for o in opts
                )
        return (
            DownloadOption(
                provider_id=self.info.id,
                item_id=item.item_id,
                option_id="unavailable",
                title=item.title,
                availability="unavailable",
                source_url=item.source_url or f"{ARXIV_ORIGIN}/abs/{arxiv_id}",
                note="arXiv 未返回该预印本的有效 PDF 记录。",
            ),
        )


__all__ = ["ArxivBooksProvider", "DoabBooksProvider"]
