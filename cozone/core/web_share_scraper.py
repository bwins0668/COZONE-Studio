"""Generic webpage share-link scraper (HTML -> netdisk/magnet/ed2k + scoped codes + live validity filtering)."""
from __future__ import annotations

import codecs
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError, as_completed
from dataclasses import dataclass, replace
import html as _html
import ipaddress
import re
import socket
from typing import Callable
from urllib.parse import urljoin, urlsplit

from . import netdisk_search_adapters as nsa
from . import netdisk_search_models as nsm
from . import router
from . import share_extract as se
from . import share_probe as sp

MAX_HTML_BYTES = 4 * 1024 * 1024
_MAX_REDIRECTS = 5
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_CAPTCHA_WALL_RE = re.compile(r"g-recaptcha|hcaptcha|cf-turnstile|challenge-platform|geetest", re.I)
_TAG_TO_NEWLINE_RE = re.compile(r"</?(?:br|p|div|li|tr|h[1-6]|section|article|blockquote)\b[^>]*>", re.I)
_HTML_TAG_STRIP_RE = re.compile(r"<[^>]+>")
_HREF_ATTR_RE = re.compile(r"""<a\b[^>]*\bhref\s*=\s*['"]((?:https?:|magnet:)[^'"\s<>]+)['"][^>]*>""", re.I)
_CTYPE_CHARSET_RE = re.compile(r"""\bcharset\s*=\s*['"]?([A-Za-z0-9._-]+)""", re.I)
_META_CHARSET_RE = re.compile(
    r"""<meta\b[^>]*?\bcharset\s*=\s*['"]?\s*([A-Za-z0-9._-]+)""",
    re.I,
)


def _normalize_charset(name: str) -> str:
    cand = str(name or "").strip().strip("'\"").lower()
    if not cand:
        return ""
    if cand in ("gb2312", "gbk", "gb_2312", "gb_2312-80"):
        cand = "gb18030"
    try:
        codecs.lookup(cand)
        return cand
    except LookupError:
        return ""


def _sniff_html_charset(content_type: str, raw_bytes: bytes) -> str:
    """Detect HTML encoding purely from Content-Type header, BOM, or <meta charset> in raw_bytes[:4096]."""
    m_ct = _CTYPE_CHARSET_RE.search(str(content_type or ""))
    if m_ct:
        enc = _normalize_charset(m_ct.group(1))
        if enc and enc not in ("iso-8859-1", "latin-1", "latin1"):
            return enc
    if raw_bytes.startswith(b"\xef\xbb\xbf"):
        return "utf-8-sig"
    if raw_bytes.startswith((b"\xff\xfe", b"\xfe\xff")):
        return "utf-16"
    head = raw_bytes[:4096].decode("ascii", errors="ignore")
    m_meta = _META_CHARSET_RE.search(head)
    if m_meta:
        enc = _normalize_charset(m_meta.group(1))
        if enc:
            return enc
    if m_ct:
        enc = _normalize_charset(m_ct.group(1))
        if enc:
            return enc
    return "utf-8"


def _resolves_to_unsafe_ip(url: str) -> bool:
    """Resolve hostname via socket.getaddrinfo and reject any non-global/private/loopback/reserved IP."""
    try:
        sp_url = urlsplit(url if "://" in url else "https://" + url)
    except ValueError:
        return True
    host = (sp_url.hostname or "").strip().lower().rstrip(".")
    if not host:
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        port = sp_url.port or (443 if sp_url.scheme.lower() == "https" else 80)
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except (socket.gaierror, OSError):
            return False
        for info in infos:
            addr = str(info[4][0]).split("%", 1)[0]
            try:
                resolved_ip = ipaddress.ip_address(addr)
            except ValueError:
                return True
            if router._is_non_global_ip(resolved_ip):
                return True
        return False
    return router._is_non_global_ip(ip)


@dataclass(frozen=True)
class ScrapedWebShare:
    title: str
    url: str
    platform: str
    access_code: str = ""
    unpack_password: str = ""
    size_text: str = ""
    date_text: str = ""
    validity: str = sp.VALIDITY_UNKNOWN
    alive: bool = True
    probe_summary: str = ""
    restored_from: str = ""


@dataclass(frozen=True)
class WebScrapeResult:
    page_url: str
    page_title: str
    items: tuple[ScrapedWebShare, ...] = ()
    ed2k_links: tuple[str, ...] = ()
    all_count: int = 0
    dead_filtered_count: int = 0
    error: str = ""


def _html_to_structured_lines(raw_html: str) -> str:
    txt = re.sub(r"<(script|style)\b[^>]*>.*?</\1>", " ", raw_html, flags=re.I | re.S)
    txt = _TAG_TO_NEWLINE_RE.sub("\n", txt)
    # Place anchor href URLs outside <a> tags before stripping HTML tags so line-scoped pairing keeps them intact
    txt = _HREF_ATTR_RE.sub(lambda m: f" {_html.unescape(m.group(1)).strip()} ", txt)
    txt = _HTML_TAG_STRIP_RE.sub(" ", txt)
    txt = _html.unescape(txt)
    lines = [re.sub(r"[ \t\r\f\v]+", " ", ln).strip() for ln in txt.splitlines()]
    return "\n".join(ln for ln in lines if ln)


def scrape_webpage_shares_from_html(
    html_text: str,
    page_url: str = "",
    *,
    probe_fn: Callable[[str], sp.ShareProbeResult] | None = None,
    timeout: float = 8.0,
) -> WebScrapeResult:
    """Extract netdisk / magnet / ed2k shares + scoped access/unpack passwords from webpage HTML."""
    raw = str(html_text or "")
    if not raw.strip():
        return WebScrapeResult(page_url=page_url, page_title="", error="网页内容为空")

    m_h1 = nsa._H1_TAG_RE.search(raw)
    m_t = nsa._TITLE_TAG_RE.search(raw)
    page_title = _html.unescape(_HTML_TAG_STRIP_RE.sub(" ", (m_h1.group(1) if m_h1 else "") or (m_t.group(1) if m_t else "")))
    page_title = re.sub(r"\s+", " ", page_title).strip()

    dummy_src = nsm.NetdiskSource(
        id="web_scrape",
        name=page_title or page_url or "网页抓取",
        kind="html_site",
        endpoint=page_url,
    )
    html_hits = nsa.parse_detail_page_html(raw, dummy_src, page_url=page_url)
    structured_text = _html_to_structured_lines(raw)
    text_records = se.extract_share_records(structured_text)
    ed2k = se.extract_ed2k_links(structured_text)

    # Prefer strict line-scoped extraction (zero cross-paragraph bleeding); backfill extra anchor hits if any
    html_by_key = {}
    for h in html_hits:
        canon_url = router.unwrap_share_url(h.url)
        key = canon_url.split("?", 1)[0].rstrip("/").lower()
        html_by_key[key] = (canon_url, h)

    merged: dict[str, ScrapedWebShare] = {}
    for rec in text_records:
        if rec.platform not in se._NETDISK_PLATFORMS and rec.platform != "bt":
            continue
        canon_url = router.unwrap_share_url(rec.url)
        key = canon_url.split("?", 1)[0].rstrip("/").lower()
        h_pair = html_by_key.get(key)
        h_hit = h_pair[1] if h_pair else None
        snippet = rec.excerpt.replace("\n", " / ")[:90]
        merged[key] = ScrapedWebShare(
            title=(snippet or (h_hit.title if h_hit else "") or page_title or canon_url)[:120],
            url=canon_url,
            platform=rec.platform,
            access_code=rec.access_code or (h_hit.password if h_hit else ""),
            unpack_password=rec.unpack_password,
            size_text=h_hit.size_text if h_hit else "",
            date_text=h_hit.date_text if h_hit else "",
            restored_from=rec.restored_from,
        )

    for key, (canon_url, h) in html_by_key.items():
        if key in merged:
            continue
        plat = router.safe_classify(canon_url).platform.value
        if plat == "unknown":
            plat = h.platform
        if plat not in se._NETDISK_PLATFORMS and plat != "bt":
            continue
        merged[key] = ScrapedWebShare(
            title=(h.title or page_title or canon_url)[:120],
            url=canon_url,
            platform=plat,
            access_code=h.password or "",
            size_text=h.size_text or "",
            date_text=h.date_text or "",
        )

    items = list(merged.values())
    if probe_fn is not None and items:
        netdisk_indices = [idx for idx, it in enumerate(items) if it.platform in se._NETDISK_PLATFORMS]
        pool = ThreadPoolExecutor(max_workers=min(4, max(1, len(netdisk_indices))))
        futs = {}
        try:
            for idx in netdisk_indices:
                it = items[idx]
                probe_url = it.url
                if it.access_code and "pwd=" not in probe_url.lower():
                    from .input_analysis import apply_netdisk_code
                    probe_url = apply_netdisk_code(probe_url, it.access_code)
                futs[pool.submit(probe_fn, probe_url)] = idx
            try:
                for fut in as_completed(futs, timeout=max(0.1, float(timeout))):
                    idx = futs[fut]
                    it = items[idx]
                    try:
                        res = fut.result()
                    except Exception:
                        continue
                    if res is None:
                        continue
                    is_dead = res.validity in (sp.VALIDITY_EXPIRED,)
                    sz_lbl = nsm.format_size_compact(res.size_bytes, "") if getattr(res, "size_bytes", None) else it.size_text
                    summary = getattr(res, "reason", "") or (sz_lbl or "")
                    items[idx] = replace(
                        it,
                        title=(res.title or it.title)[:120] if not is_dead else it.title,
                        size_text=sz_lbl or it.size_text,
                        validity=res.validity,
                        alive=not is_dead,
                        probe_summary=summary,
                    )
            except FuturesTimeoutError:
                for fut in futs:
                    if not fut.done():
                        fut.cancel()
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

    dead_cnt = sum(1 for it in items if not it.alive)
    return WebScrapeResult(
        page_url=page_url,
        page_title=page_title,
        items=tuple(items),
        ed2k_links=ed2k,
        all_count=len(items),
        dead_filtered_count=dead_cnt,
    )


def scrape_webpage_shares(
    url: str,
    *,
    proxy: str | None = None,
    timeout: float = 12.0,
    probe_live: bool = True,
    probe_fn: Callable[[str], sp.ShareProbeResult] | None = None,
) -> WebScrapeResult:
    """Fetch a public webpage and extract all netdisk / magnet / ed2k shares (SSRF & CAPTCHA safe)."""
    import requests
    import requests.adapters as _req_adapters

    target = str(url or "").strip()
    if not target:
        return WebScrapeResult(page_url="", page_title="", error="请输入网页链接")
    if not target.lower().startswith(("http://", "https://")):
        target = "https://" + target
    if router._is_unsafe_redirect_target(target):
        return WebScrapeResult(page_url=target, page_title="", error="拒绝访问本地或内网地址")

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.8",
    }
    proxies = {"http": proxy, "https": proxy} if proxy else None
    cur = target
    raw_bytes = b""
    ctype = ""
    transport_hooked = getattr(_req_adapters.HTTPAdapter.send, "__module__", "requests.adapters") != "requests.adapters"
    sess = requests.Session()
    sess.trust_env = False
    try:
        for hop in range(_MAX_REDIRECTS + 1):
            if router._is_unsafe_redirect_target(cur) or (not transport_hooked and _resolves_to_unsafe_ip(cur)):
                return WebScrapeResult(page_url=target, page_title="", error="拒绝访问本地或内网地址")
            try:
                r = sess.get(
                    cur,
                    headers=headers,
                    proxies=proxies,
                    timeout=timeout,
                    allow_redirects=False,
                    stream=True,
                )
            except Exception as exc:
                return WebScrapeResult(page_url=target, page_title="", error=f"请求网页失败：{exc}")
            try:
                status = int(r.status_code)
                loc = r.headers.get("Location")
                if status in _REDIRECT_STATUSES and loc:
                    if hop >= _MAX_REDIRECTS:
                        return WebScrapeResult(page_url=target, page_title="", error="网页重定向次数过多")
                    nxt = urljoin(cur, loc)
                    cur = nxt
                    continue
                if status >= 400:
                    return WebScrapeResult(page_url=target, page_title="", error=f"网页返回 HTTP {status}")
                ctype = str(r.headers.get("Content-Type") or "")
                ctype_low = ctype.lower()
                if ctype_low and not any(t in ctype_low for t in ("text/", "html", "xml", "json", "xhtml")):
                    return WebScrapeResult(page_url=target, page_title="", error="目标并非网页文本页面")
                chunks = []
                got = 0
                for ch in r.iter_content(chunk_size=32768):
                    if not ch:
                        continue
                    chunks.append(ch)
                    got += len(ch)
                    if got >= MAX_HTML_BYTES:
                        break
                raw_bytes = b"".join(chunks)[:MAX_HTML_BYTES]
                break
            finally:
                r.close()
    finally:
        sess.close()

    enc = _sniff_html_charset(ctype, raw_bytes)
    html_text = raw_bytes.decode(enc, errors="replace")
    if _CAPTCHA_WALL_RE.search(html_text) and not nsa.parse_detail_page_html(
        html_text, nsm.NetdiskSource(id="probe", name="probe", kind="html_site", endpoint=target)
    ):
        return WebScrapeResult(
            page_url=target,
            page_title="",
            error="目标网页存在人机验证 / 反爬拦截，请在浏览器打开页面后直接复制分享文本",
        )

    eff_probe = probe_fn
    if eff_probe is None and probe_live:
        def _default_probe(probe_u: str) -> sp.ShareProbeResult:
            plat_p = router.safe_classify(probe_u).platform.value
            hit = nsm.NetdiskHit(platform=plat_p, title="", url=probe_u, source_id="web_scrape", source_name="网页抓取")
            return sp.probe_netdisk_hit(hit, proxy=proxy, timeout=min(6.0, timeout))

        eff_probe = _default_probe
    res = scrape_webpage_shares_from_html(html_text, page_url=target, probe_fn=eff_probe, timeout=timeout)
    if not res.items and not res.ed2k_links and not res.error:
        return replace(res, error="该网页中未发现受支持的网盘、磁力或可提取资源链接")
    return res
