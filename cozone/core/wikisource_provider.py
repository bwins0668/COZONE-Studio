"""Public Wikisource works and its officially advertised EPUB export service.

Only public namespace-0 works are searched. An export candidate is not a
guarantee that the remote generator is available or has included every chapter;
the collection worker still checks the actual downloaded EPUB before publish.
Constructing this provider never accesses settings, files, accounts or network.
"""
from __future__ import annotations

import hashlib
import json
import re
from urllib.parse import quote, urlencode, urlsplit

from .aggregation_http import fetch_document
from .aggregation_models import CatalogItem, DownloadOption, ProviderInfo, SearchPage
from .media_transport import MediaCancelled

MAX_BODY = 4 * 1024 * 1024
MAX_OFFSET = 10000
_LANGUAGE = re.compile(r"[a-z][a-z0-9-]{0,11}\Z", re.ASCII)
_PAGE_ID = re.compile(r"[1-9][0-9]{0,13}\Z", re.ASCII)
_CURSOR = re.compile(r"(0|[1-9][0-9]{0,4}):([0-9a-f]{16})\Z", re.ASCII)
_EXPORT = "https://ws-export.wmcloud.org/"
_NOTE = "公开作品页面的 EPUB 导出；章节完整性取决于来源的子页结构，许可及版本请核对来源。"
_NOISE = re.compile("|".join((
    "判决书", "裁定书", "决定书", "调解书", "纠纷", "人民法院", "人民检察院", "公安局",
    "有限公司", "股份有限公司", "著作权", "商标", "专利", "行政复议")))



def _check(cancel):
    if cancel is not None and cancel():
        raise MediaCancelled("维基文库查询已取消")


def _text(value, maximum=1024):
    if not isinstance(value, str):
        return ""
    return " ".join(value.replace("\x00", "").split())[:maximum]


def _public_page(row):
    if (not isinstance(row, dict) or row.get("ns") != 0 or type(row.get("ns")) is not int
            or type(row.get("pageid")) is not int or not 0 < row["pageid"] < 10 ** 14
            or "missing" in row or "invalid" in row
            or row.get("contentmodel", "wikitext") != "wikitext"):
        return False
    title = _text(row.get("title"))
    props = row.get("pageprops", {})
    return (bool(title) and not _NOISE.search(title)
            and isinstance(props, dict) and "disambiguation" not in props)


def validate_wikisource_config(config):
    """Pure closed config for source-store and provider validation parity."""
    if not isinstance(config, dict) or set(config) - {"language"}:
        raise ValueError("维基文库配置只支持 language")
    language = config.get("language", "zh")
    if (not isinstance(language, str) or not _LANGUAGE.fullmatch(language)
            or language in ("www", "beta")):
        raise ValueError("维基文库语言须为小写站点代码，例如 zh、en 或 fr")
    return {"language": language}


class WikisourceProvider:
    def __init__(self, fetch=None, *, provider_id="wikisource", name="维基文库", enabled=True,
                 language="zh"):
        self.language = validate_wikisource_config({"language": language})["language"]
        self.origin = "https://" + language + ".wikisource.org"
        self.api = self.origin + "/w/api.php"
        self.info = ProviderInfo(provider_id, name, "ebooks", homepage=self.origin,
            description="公开作品与诗文，使用官方 WS Export 导出 EPUB；不是需账号书库，整部章节以来源为准。",
            enabled=enabled)
        self._fetch = fetch if fetch is not None else fetch_document
        if not callable(self._fetch):
            raise ValueError("维基文库请求接口必须可调用")

    def _get(self, params, *, cancel, timeout, proxy):
        _check(cancel)
        url = self.api + "?" + urlencode(dict(action="query", format="json", formatversion=2,
                                             maxlag=5, **params))
        response = self._fetch(url, cancel=cancel, timeout=timeout, max_bytes=MAX_BODY, proxy=proxy)
        _check(cancel)
        parsed = urlsplit(response.url)
        try:
            valid = (parsed.scheme == "https" and parsed.hostname == urlsplit(self.origin).hostname
                and parsed.port in (None, 443) and parsed.username is None and parsed.password is None
                and not parsed.fragment and parsed.path == "/w/api.php")
        except ValueError:
            valid = False
        if not valid:
            raise ValueError("维基文库元数据跳转到了非预期来源")
        raw = response.body
        if (not isinstance(raw, bytes) or len(raw) > MAX_BODY
                or getattr(response, "body_truncated", False)
                or not response.content_type.lower().startswith("application/json")):
            raise ValueError("维基文库未返回完整 JSON 书目，请稍后重试")
        try:
            document = json.loads(raw)
        except (ValueError, RecursionError):
            raise ValueError("维基文库返回的书目无法解析") from None
        if not isinstance(document, dict):
            raise ValueError("维基文库书目不是对象")
        if "error" in document:
            error = document["error"]
            detail = _text(error.get("info"), 512) if isinstance(error, dict) else ""
            raise ValueError("维基文库查询失败" + ("：" + detail if detail else ""))
        return document

    def _item(self, row):
        title = _text(row["title"])
        source_url = self.origin + "/wiki/" + quote(title.replace(" ", "_"), safe="/")
        return CatalogItem(self.info.id, str(row["pageid"]), "ebooks", title,
            language=self.language, source_url=source_url, formats=("EPUB",),
            description=_NOTE, license="原著及转录许可请查看来源页面",
            evidence=("Wikisource namespace 0 public work page", "Official WS Export EPUB endpoint"))

    def search(self, query, *, cursor="", limit=25, cancel=None, timeout=25, proxy=None):
        _check(cancel)
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError("每页数量须为 1 至 50")
        if not isinstance(cursor, str) or len(cursor) > 64:
            raise ValueError("维基文库分页无效")
        if (not isinstance(query, str) or len(query.encode("utf-8")) > 1024
                or any(ord(c) < 32 or ord(c) == 127 for c in query)):
            raise ValueError("维基文库搜索词无效或过长")
        query = query.strip()
        if not query:
            if cursor:
                raise ValueError("空搜索词不能使用分页")
            return SearchPage(self.info.id, (), warnings=("请输入作品名称或关键词",))
        identity = hashlib.sha256(
            "\0".join((self.info.id, self.origin, query, str(limit))).encode("utf-8")).hexdigest()[:16]
        offset = 0
        if cursor:
            match = _CURSOR.fullmatch(cursor) if isinstance(cursor, str) else None
            if not match or match[2] != identity or int(match[1]) > MAX_OFFSET:
                raise ValueError("维基文库分页不属于当前搜索")
            offset = int(match[1])
        params = dict(generator="search", gsrnamespace=0, gsrsearch=query, gsrlimit=limit,
                      prop="info|pageprops", inprop="url")
        if offset:
            params["gsroffset"] = offset
        document = self._get(params, cancel=cancel, timeout=timeout, proxy=proxy)
        root = document.get("query", {})
        pages = root.get("pages", []) if isinstance(root, dict) else None
        if not isinstance(pages, list) or len(pages) > limit:
            raise ValueError("维基文库书目列表无效或超过上限")
        # MediaWiki generator order is carried by index, not the page-id order.
        rows = sorted(pages, key=lambda r: r.get("index", 10 ** 9)
                      if isinstance(r, dict) and type(r.get("index")) is int else 10 ** 9)
        seen, items = set(), []
        for row in rows:
            _check(cancel)
            if _public_page(row) and row["pageid"] not in seen:
                seen.add(row["pageid"])
                items.append(self._item(row))
        next_cursor = ""
        continuation = document.get("continue", {})
        if not isinstance(continuation, dict):
            raise ValueError("维基文库分页数据无效")
        if "gsroffset" in continuation:
            value = continuation["gsroffset"]
            if type(value) is not int or value <= offset:
                raise ValueError("维基文库返回了无效的下一页")
            if value <= MAX_OFFSET:
                next_cursor = str(value) + ":" + identity
        truncated = bool(continuation) and not next_cursor
        warnings = ("来源分页达到查询上限，请缩小关键词",) if truncated else ()
        return SearchPage(self.info.id, tuple(items), next_cursor=next_cursor,
                          warnings=warnings, truncated=truncated)

    def detail(self, item, *, cancel=None, timeout=25, proxy=None):
        _check(cancel)
        if (not isinstance(item, CatalogItem) or item.kind != "ebooks" or item.redacted
                or item.provider_id != self.info.id or not _PAGE_ID.fullmatch(item.item_id)):
            raise ValueError("该作品不属于此维基文库来源")
        document = self._get(dict(pageids=item.item_id, prop="info|pageprops", inprop="url"),
                             cancel=cancel, timeout=timeout, proxy=proxy)
        root = document.get("query", {})
        pages = root.get("pages", []) if isinstance(root, dict) else None
        if not isinstance(pages, list) or len(pages) > 1:
            raise ValueError("维基文库详情无效")
        if not pages or not _public_page(pages[0]) or str(pages[0]["pageid"]) != item.item_id:
            return (DownloadOption(self.info.id, item.item_id, "epub-3", title=item.title,
                format="EPUB", mime="application/epub+zip", availability="unavailable",
                source_url=item.source_url, note="作品已移除、不是正文或属于消歧义页，未提供导出"),)
        current = self._item(pages[0])
        url = _EXPORT + "?" + urlencode(dict(format="epub-3", lang=self.language, page=current.title))
        return (DownloadOption(self.info.id, item.item_id, "epub-3", title=current.title,
            url=url, format="EPUB", mime="application/epub+zip", availability="public",
            source_url=current.source_url, license=current.license, evidence=current.evidence,
            note=_NOTE + " 服务不可用或返回登录/验证页面时不会保存为电子书。"),)


__all__ = ["WikisourceProvider", "validate_wikisource_config"]
