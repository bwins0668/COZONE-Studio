"""OpenAlex open-access books, verified by a real PDF probe before listing.

OpenAlex is a public scholarly index.  A work being OA in metadata is not proof
that its publisher link still serves a complete PDF, so every candidate is
probed and only a 200 response with a ``%PDF-`` prefix becomes a download
option.  The ordinary collection worker still validates the complete file.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from urllib.parse import quote, urlencode, urlsplit

from .aggregation_http import fetch_document
from .aggregation_models import CatalogItem, DownloadOption, ProviderInfo, SearchPage
from .media_transport import MediaCancelled

ORIGIN = "https://api.openalex.org"
MAX_BODY = 4 * 1024 * 1024
MAX_ITEMS = 50
MAX_PROBE_WORKERS = 4
MAX_CANDIDATES = 3
MAX_PROBED_WORKS = 12
MIN_PDF_BYTES = 64 * 1024
_PROBE_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124 Safari/537.36"
_CONTENT_RANGE = re.compile(r"/([1-9][0-9]{0,18})\s*\Z")
_WORK_ID = re.compile(r"[A-Za-z][A-Za-z0-9]{1,31}\Z", re.ASCII)
_NEXT_ID = re.compile(r"[1-9][0-9]{0,3}\Z", re.ASCII)
_BINARY_TITLE = re.compile(r"\.(?:apk|zip|exe|iso|dmg|rar|7z|tar|gz)\s*$", re.I)
_PDF_PATH = re.compile(r"(?:\.pdf\s*$|/pdf(?:/|$)|/download(?:/|$))", re.I)
_USER_AGENT = "COZONE ebook search"


def _check(cancel) -> None:
    if cancel is not None and cancel():
        raise MediaCancelled("OpenAlex 查询已取消")


def _text(value, maximum=2048) -> str:
    return (" ".join(value.replace("\x00", "").split())[:maximum]
            if isinstance(value, str) else "")


def _query(value) -> str:
    if (not isinstance(value, str) or len(value.encode("utf-8")) > 1024
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise ValueError("OpenAlex 搜索词无效或过长")
    return " ".join(value.split())


def _https(value) -> str:
    if (not isinstance(value, str) or not value or len(value) > 8192
            or any(ord(char) < 33 or ord(char) == 127 for char in value) or "\\" in value):
        return ""
    try:
        parts = urlsplit(value)
        host = (parts.hostname or "").lower()
        if (parts.scheme != "https" or not host or parts.port not in (None, 443)
                or parts.username is not None or parts.password is not None):
            return ""
        if host in ("localhost", "127.0.0.1", "::1") or host.endswith((".local", ".internal")):
            return ""
    except ValueError:
        return ""
    return value


def _authors(work) -> tuple[str, ...]:
    values = []
    for entry in work.get("authorships", [])[:16] if isinstance(work.get("authorships"), list) else ():
        if not isinstance(entry, dict):
            continue
        author = entry.get("author")
        name = _text(author.get("display_name"), 256) if isinstance(author, dict) else ""
        if name:
            values.append(name)
    return tuple(dict.fromkeys(values))


def _source_url(work) -> str:
    doi = _text(work.get("doi"), 1024)
    if doi.startswith("https://doi.org/"):
        return doi
    identifier = _text(work.get("id"), 512)
    return identifier if identifier.startswith("https://openalex.org/") else ""


def _work_id(value) -> str:
    raw = _text(value, 512)
    if raw.startswith("https://openalex.org/"):
        raw = raw.rsplit("/", 1)[-1]
    return raw if _WORK_ID.fullmatch(raw) else ""


def _pdf_urls(work) -> tuple[tuple[str, str], ...]:
    """Return (url, license) candidates, best location first, deduplicated."""
    rows = []
    seen = set()
    locations = []
    best = work.get("best_oa_location")
    if isinstance(best, dict):
        locations.append(best)
    locations.extend(row for row in work.get("locations", []) if isinstance(row, dict))
    for location in locations:
        url = _https(location.get("pdf_url"))
        if not url or url in seen:
            continue
        path = urlsplit(url).path
        # DOI landing pages are not files; probing them is pointless and can
        # make a healthy search look like a download failure.
        if "doi.org" in (urlsplit(url).hostname or "").lower() and not _PDF_PATH.search(path):
            continue
        seen.add(url)
        rows.append((url, _text(location.get("license"), 256)))
        if len(rows) >= MAX_CANDIDATES:
            break
    return tuple(rows)


def _range_probe(url, *, timeout, io_timeout=4.0, proxy=None, referer="", **_kwargs):
    """Match the app downloader's ranged GET, not just a friendly browser GET.

    Some publishers (notably Springer after an SSO redirect) serve a 303/HTML
    page for a Range request while a plain GET gets the PDF.  The application
    downloader uses ranged requests, so only a ranged PDF response is a valid
    download option.
    """
    headers = {"User-Agent": _PROBE_UA, "Accept": "application/pdf,*/*",
               "Accept-Encoding": "identity", "Range": "bytes=0-4095"}
    if referer:
        headers["Referer"] = referer
    proxies = proxy if isinstance(proxy, dict) else None
    import requests

    with requests.Session() as sess:
        sess.trust_env = False
        try:
            response = sess.get(url, headers=headers, timeout=max(1.0, min(float(timeout), 20.0)),
                                allow_redirects=True, stream=True, proxies=proxies)
        except Exception as exc:
            raise ValueError("无法连接出版方 PDF") from exc
        try:
            status = response.status_code
            content_type = response.headers.get("Content-Type", "").partition(";")[0].strip().lower()
            if status not in (200, 206) or content_type not in ("application/pdf", "application/octet-stream"):
                raise ValueError("出版方未返回 PDF")
            chunk = next(response.iter_content(4096), b"")
            if not chunk.startswith(b"%PDF-"):
                raise ValueError("出版方未返回 PDF 前导")
            total = None
            if status == 206:
                match = _CONTENT_RANGE.search(response.headers.get("Content-Range", ""))
                if match:
                    total = int(match.group(1))
            elif response.headers.get("Content-Length", "").isdigit():
                total = int(response.headers["Content-Length"])
            if total is not None and total <= 0:
                total = None
            return total or len(chunk)
        finally:
            response.close()


def _probe(url, *, probe, cancel, deadline, proxy):
    if time.monotonic() >= deadline:
        raise TimeoutError("OpenAlex 文件探测超时")
    _check(cancel)
    size = probe(url, timeout=max(1.0, min(12.0, deadline - time.monotonic())),
                 io_timeout=4.0, proxy=proxy, referer="https://openalex.org/")
    _check(cancel)
    if type(size) is not int or size <= 0:
        raise ValueError("未确认公开 PDF 响应")
    return size


@dataclass(frozen=True)
class _Cached:
    at: float
    item: CatalogItem
    option: DownloadOption


class OpenAlexBooksProvider:
    """Public OpenAlex books; every listed option passed a bounded PDF probe."""

    def __init__(self, fetch=None, *, probe=None, verify=None, provider_id="openalex_books",
                 name="OpenAlex 开放图书", cache_seconds=600):
        self._fetch = fetch or fetch_document
        self._probe = probe or _range_probe
        self._verify = verify if verify is not None else self._verify_download
        self._cache = {}
        self._cache_seconds = max(0.0, float(cache_seconds))
        self.info = ProviderInfo(provider_id, name, "ebooks", homepage="https://openalex.org/",
                                 description="开放获取图书索引；只列经应用下载器预下载校验的完整 PDF。",
                                 enabled=True)

    def _get(self, url, *, cancel, timeout, proxy):
        _check(cancel)
        response = self._fetch(url, cancel=cancel, timeout=timeout, max_bytes=MAX_BODY, proxy=proxy,
                               user_agent=_USER_AGENT)
        _check(cancel)
        parts = urlsplit(response.url)
        if (parts.scheme != "https" or parts.hostname != "api.openalex.org"
                or parts.port not in (None, 443) or parts.username is not None
                or parts.password is not None or not parts.path.startswith("/works")):
            raise ValueError("OpenAlex 元数据跳转到了非预期来源")
        raw = response.body
        if (not isinstance(raw, bytes) or len(raw) > MAX_BODY
                or getattr(response, "body_truncated", False)
                or not response.content_type.lower().startswith("application/json")):
            raise ValueError("OpenAlex 未返回完整 JSON 书目")
        try:
            value = json.loads(raw.decode("utf-8-sig"))
        except (UnicodeError, ValueError, RecursionError):
            raise ValueError("OpenAlex 书目无法解析") from None
        if not isinstance(value, dict):
            raise ValueError("OpenAlex 书目结构无效")
        return value

    @staticmethod
    def _expression(query, limit, page):
        return (ORIGIN + "/works?" + urlencode({
            "search": query, "filter": "type:book,is_oa:true", "per-page": limit, "page": page,
            "select": "id,display_name,publication_year,authorships,best_oa_location,locations,doi,language",
        }))

    def _one(self, work, *, probe, cancel, deadline, proxy, verify=None):
        if not isinstance(work, dict):
            return None
        title = _text(work.get("display_name"), 2048)
        identifier = _work_id(work.get("id"))
        if not title or not identifier or _BINARY_TITLE.search(title):
            return None
        candidates = _pdf_urls(work)
        if not candidates:
            return None
        license_text = ""
        for url, license_value in candidates:
            _check(cancel)
            try:
                size = _probe(url, probe=probe, cancel=cancel, deadline=deadline, proxy=proxy)
            except Exception:
                if cancel is not None and cancel():
                    raise
                continue
            if size < MIN_PDF_BYTES:
                continue
            license_text = license_value or license_text
            source_url = _source_url(work)
            item = CatalogItem(self.info.id, identifier, "ebooks", title,
                               creators=_authors(work), year=str(work.get("publication_year") or "")[:64],
                               language=_text(work.get("language"), 64), source_url=source_url,
                               formats=("PDF",), description="OpenAlex 开放获取图书；下载前已探测 PDF 响应。",
                               evidence=("openalex:works-book-oa", "probe:pdf-prefix"))
            option = DownloadOption(self.info.id, identifier, hashlib.sha256(url.encode()).hexdigest()[:24],
                                    title=title, url=url, format="pdf", mime="application/pdf",
                                    size_bytes=size, availability="public", source_url=source_url,
                                    license=license_text, is_original=True,
                                    evidence=("openalex:best-oa-location", "probe:pdf-prefix"),
                                    note="OpenAlex 开放获取 PDF；保存时仍会校验完整文件。")
            checker = verify if verify is not None else self._verify
            try:
                if not checker(item, option):
                    continue
            except Exception:
                if cancel is not None and cancel():
                    raise
                continue
            return item, option
        return None

    @staticmethod
    def _verify_download(item, option):
        """Use the application's own downloader once, then delete the probe copy.

        A publisher can answer a HEAD/Range probe with a PDF while the real
        collection worker receives an HTML login page.  The only honest test is
        the same spec/downloader/validator the user's click will use.
        """
        if option.size_bytes is None or not MIN_PDF_BYTES <= option.size_bytes <= 16 * 1024 * 1024:
            return False
        import io
        import tempfile
        from pathlib import Path

        from .collection_admission import create_collection_spec
        from .ebook_validation import validate_ebook_file
        from .events import Emitter
        from ..engines.base import MediaDownloader

        with tempfile.TemporaryDirectory(prefix="cozone-openalex-") as folder:
            target = Path(folder) / "candidate.pdf"
            spec = create_collection_spec(item, option, folder, selected=True)
            downloader = MediaDownloader(spec, Emitter(io.StringIO()))
            downloader.fetch(option.url, target, size=option.size_bytes)
            downloader.wait()
            if not target.is_file():
                return False
            validate_ebook_file(target, "pdf")
            return True

    def search(self, query, *, cursor="", limit=25, cancel=None, timeout=25, proxy=None):
        query = _query(query)
        if type(limit) is not int or not 1 <= limit <= MAX_ITEMS:
            raise ValueError("OpenAlex 每页数量须为1至50")
        page = 1 if cursor == "" else int(cursor) if isinstance(cursor, str) and _NEXT_ID.fullmatch(cursor) else 0
        if not 1 <= page <= 100:
            raise ValueError("OpenAlex 翻页编号无效")
        if not query:
            return SearchPage(self.info.id, (), warnings=("请输入书名、作者或主题。",))
        deadline = time.monotonic() + max(1.0, min(float(timeout), 45.0))
        document = self._get(self._expression(query, limit, page), cancel=cancel,
                             timeout=max(1.0, deadline - time.monotonic()), proxy=proxy)
        meta, results = document.get("meta"), document.get("results")
        if not isinstance(meta, dict) or not isinstance(results, list) or len(results) > limit:
            raise ValueError("OpenAlex 搜索结构无效")
        # Probe candidates in parallel; publishers often advertise a PDF link
        # that now returns a 403 or HTML page, and those must not appear.
        # Keep a single search inside the workspace detail budget even when
        # many publisher hosts stall.  OpenAlex relevance order is preserved.
        work_rows = results[:MAX_PROBED_WORKS]
        with ThreadPoolExecutor(max_workers=MAX_PROBE_WORKERS) as pool:
            futures = [pool.submit(self._one, work, probe=self._probe, cancel=cancel,
                                   deadline=deadline, proxy=proxy) for work in work_rows]
            found = []
            for future in futures:
                try:
                    found.append(future.result())
                except Exception:
                    if cancel is not None and cancel():
                        raise
                    found.append(None)
        items, options = [], {}
        for value in found:
            if value is None:
                continue
            item, option = value
            if item.item_id in options:
                continue
            items.append(item)
            options[item.item_id] = option
            self._cache[item.item_id] = _Cached(time.monotonic(), item, option)
        if len(self._cache) > 128:
            for key in list(self._cache)[:len(self._cache) - 128]:
                self._cache.pop(key, None)
        total = meta.get("count")
        next_cursor = str(page + 1) if type(total) is int and total > page * limit and page < 100 else ""
        warnings = ("OpenAlex 只列出已探测到真实 PDF 前导的开放获取图书。",)
        if not items and results:
            warnings += ("本次结果的出版方链接没有可确认的完整 PDF；可换关键词或使用其他书源。",)
        return SearchPage(self.info.id, tuple(items), next_cursor=next_cursor,
                          warnings=tuple(warnings), truncated=len(work_rows) < len(results))

    def detail(self, item, *, cancel=None, timeout=25, proxy=None):
        _check(cancel)
        if (not isinstance(item, CatalogItem) or item.kind != "ebooks" or item.provider_id != self.info.id
                or not _WORK_ID.fullmatch(item.item_id)):
            raise ValueError("该作品不属于此 OpenAlex 来源")
        cached = self._cache.get(item.item_id)
        if cached is not None and time.monotonic() - cached.at <= self._cache_seconds:
            return (cached.option,)
        deadline = time.monotonic() + max(1.0, min(float(timeout), 45.0))
        url = ORIGIN + "/works/" + quote(item.item_id) + "?" + urlencode({
            "select": "id,display_name,publication_year,authorships,best_oa_location,locations,doi,language"})
        document = self._get(url, cancel=cancel, timeout=max(1.0, deadline - time.monotonic()), proxy=proxy)
        value = self._one(document, probe=self._probe, cancel=cancel, deadline=deadline, proxy=proxy)
        if value is None:
            return (DownloadOption(self.info.id, item.item_id, "no-verified-pdf", title=item.title,
                                   availability="unavailable", source_url=item.source_url,
                                   note="OpenAlex 记录的出版方链接当前没有可确认的完整 PDF。"),)
        item_value, option = value
        self._cache[item_value.item_id] = _Cached(time.monotonic(), item_value, option)
        return (option,)


__all__ = ["OpenAlexBooksProvider"]
