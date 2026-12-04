"""蓝奏云匿名分享解析（P2）：分享页 HTML → 文件夹分页 / 单文件 ajax 取参 → 探测直链。

Original implementation; protocol facts (endpoints, form fields, JS variable names, the public
acw_sc__v2 transform) observed statically in an AGPL-3.0 reference, no code ported.  The WAF
challenge is a fixed public computation a browser's JS would do -- never a human verification:
slider / captcha pages raise NetdiskVerifyRequired and are left to the user.  Session cookies
(acw_sc__v2 / down_ip) live in the task session only; nothing is persisted.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

from ..core.errors import PermanentError, RateLimitedError, TransientError
from .netdisk import (
    NetdiskFile, NetdiskHttp, NetdiskLink, NetdiskPasswordRequired, NetdiskResolver,
    NetdiskSession, NetdiskVerifyRequired,
)

LANZOU_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
             "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
_PWD_MARKERS = ("请输入密码", 'id="pwbox"', "input_password", "密码不正确", "输入密码", 'id="pwd"')
_HOST_RX = re.compile(r"^(?:[a-z0-9-]+\.)*(?:lanzou[a-z0-9-]*|lan[zs]o[ux]|lanzn|woozooo)\.(?:com|net|org|cn)$", re.I)
_ARG1 = re.compile(r"\barg1\s*=\s*'([0-9A-Fa-f]{40})'")
_POS = (15, 35, 29, 24, 33, 16, 1, 38, 10, 9, 19, 31, 40, 27, 22, 23, 25, 13, 6, 11,
        39, 18, 20, 8, 14, 21, 32, 26, 2, 30, 7, 4, 17, 5, 3, 28, 34, 37, 12, 36)
# short chunks on purpose: long digit literals are tamper-prone in this environment's write path
_MASK = "30001760" "00856006" "06150153" "30036900" "27800375"
_SIZE_RX = re.compile(r"(?:文件大小|大小)\s*[:：]\s*(?:<[^>]+>\s*)*([\d.]+\s*[KMGT]?)", re.I)
_IFRAME_RX = re.compile(r"<iframe[^>]+src=[\"']([^\"']+)[\"']")
_FILE_ID_RX = re.compile(r"(?:ajaxm|ajaxfile)\.php\?file=(\d+)")
_FILE_ID_FALLBACK_RX = re.compile(r"file=(\d+)")
_DATA_BLOCK_RX = re.compile(r"data\s*:\s*\{([^{}]*)\}", re.S)
_MAX_PAGES = 500


def is_lanzou_host(host: str) -> bool:
    return bool(_HOST_RX.fullmatch(str(host or "").strip().lower()))


def normalize(url: str) -> str:
    u = str(url or "").strip()
    if u.lower().startswith("http://"):
        u = "https://" + u[7:]
    u = u.split("#", 1)[0]
    return u.rstrip("/")


def acw_sc_v2(arg1: str) -> str:
    """The public acw_sc__v2 transform: rearrange the 40 hex chars by the fixed position table,
    then XOR with the fixed mask byte by byte.  No page script is executed."""
    q = "".join(arg1[p - 1] for p in _POS)
    return "".join(format(int(q[i:i + 2], 16) ^ int(_MASK[i:i + 2], 16), "02x") for i in range(0, 40, 2))


def challenge_cookie(html: str) -> str | None:
    match = _ARG1.search(html)
    return acw_sc_v2(match.group(1)) if match else None


def js_var(html: str, name: str) -> str | None:
    matches = re.findall(
        r"(?:(?:var|let|const)\s+)?\b" + re.escape(name) + r"\s*=\s*['\"]([^'\"]*)['\"]", html)
    for value in reversed(matches):
        if value:
            return value
    return None


def js_var_raw(html: str, name: str) -> str | None:
    match = re.search(r"(?:var|let|const)\s+" + re.escape(name) + r"\s*=\s*([^;,\n\r]+)", html)
    return match.group(1).strip().strip("'\"") if match else None


def indirect_var(html: str, key: str) -> str | None:
    """The folder page's 't': varName indirection -- read the variable name, then its value."""
    match = re.search(r"['\"]" + re.escape(key) + r"['\"]\s*:\s*([A-Za-z_][A-Za-z0-9_]*)", html)
    return js_var(html, match.group(1)) if match else None


def object_sign(html: str) -> str | None:
    """A down_p() data field ``'sign': varName`` whose variable holds the real value."""
    for name in re.findall(r"['\"]sign['\"]\s*:\s*([A-Za-z_][A-Za-z0-9_]*)", html):
        value = js_var(html, name)
        if value:
            return value
    return None


def input_value(html: str, name: str) -> str | None:
    escaped = re.escape(name)
    match = (re.search(r"<input[^>]*name=[\"']" + escaped + r"[\"'][^>]*value=[\"']([^'\"]*)[\"']", html)
             or re.search(r"<input[^>]*value=[\"']([^'\"]*)[\"'][^>]*name=[\"']" + escaped + r"[\"']", html))
    return match.group(1) if match else None


def ajax_url(html: str, origin: str, file_id: str, with_pwd: bool) -> str:
    for name in ("domain1", "domain2"):
        domain = js_var(html, name)
        if domain and "/ajax" in domain:
            return domain
    match = re.search(r"https?://[^'\"\s]+/(?:ajaxm|ajaxfile)\.php\?file=\d+", html)
    if match:
        return match.group(0)
    match = re.search(r"['\"](/?(?:ajaxm|ajaxfile)\.php\?file=\d+)['\"]", html)
    if match:
        rel = match.group(1)
        return origin + (rel if rel.startswith("/") else "/" + rel)
    match = re.search(r"url\s*:\s*['\"](https?://[^'\"]+\?file=\d+)['\"]", html)
    if match:
        return match.group(1)
    return f"{origin}/{'ajaxfile' if with_pwd else 'ajaxm'}.php?file={file_id}"


def extract_title(html: str) -> str:
    match = re.search(r"<title>([^<]*)</title>", html)
    if match:
        clean = match.group(1).replace(" - 蓝奏云", "").replace("蓝奏云", "").strip()
        if clean and "密码" not in clean and "文件" not in clean:
            return clean
    for pattern in (r"class=[\"']n[\"']>([^<]+)<",
                    r"<div[^>]*class=[\"']b[\"'][^>]*>\s*<span>([^<]+)</span>",
                    r"var\s+filename\s*=\s*['\"]([^'\"]+)['\"]",
                    r"<div[^>]*id=[\"']filenajax[\"'][^>]*>([^<]+)<"):
        match = re.search(pattern, html)
        if match:
            return match.group(1).strip()
    return ""


def parse_display_size(text: str) -> int:
    """「文件大小：1.5 M」/「大小:2048」 or a bare listing size (「3 K」) -> bytes (1024-based)."""
    raw = str(text or "")
    labelled = _SIZE_RX.search(raw)
    match = re.fullmatch(r"\s*([\d.]+)\s*([KMGT]?)\s*", labelled.group(1) if labelled else raw, re.I)
    if not match:
        return 0
    try:
        value = float(match.group(1))
    except ValueError:
        return 0
    return int(value * {"": 1, "K": 1024, "M": 1024 ** 2, "G": 1024 ** 3, "T": 1024 ** 4}[match.group(2).upper()])


def validate_ajax(data: dict) -> None:
    if data.get("zt") == 1:
        return
    inf = str(data.get("inf") or "")
    if "密码" in inf or "提取码" in inf:
        raise NetdiskPasswordRequired("蓝奏提取码错误，请检查后重新解析")
    if any(word in inf for word in ("不存在", "取消", "过期", "删除")):
        raise PermanentError("蓝奏文件已取消分享或不存在")
    if any(word in inf for word in ("频繁", "次数", "稍后")):
        raise RateLimitedError("蓝奏请求过于频繁，请稍后再试")
    raise PermanentError("蓝奏解析失败，请确认分享链接和提取码后重试")


def _total_size(result) -> int:
    content_range = result.header("Content-Range")
    if "/" in content_range:
        total = content_range.rsplit("/", 1)[-1].strip()
        if total.isdigit():
            return int(total)
    if result.status == 200:
        length = result.header("Content-Length").strip()
        if length.isdigit():
            return int(length)
    return 0


@dataclass(frozen=True)
class _Page:
    share_url: str
    origin: str
    title: str
    is_folder: bool
    needs_pwd: bool
    html: str
    folder_params: tuple | None
    display_size: int


class LanzouResolver(NetdiskResolver):
    platform = "lanzou"
    supports_guest_download = True

    def __init__(self, http: NetdiskHttp):
        self.http = http
        self._pages: dict[str, _Page] = {}

    def open_session(self, url: str, pwd: str = "") -> NetdiskSession:
        page = self._resolve_page(url)
        if page.needs_pwd and not pwd:
            raise NetdiskPasswordRequired("此蓝奏分享需要提取码，请在抓取页的提取码框填写（或在链接后附加 ?pwd=xxxx）后重新开始")
        self._pages[page.share_url] = page
        return NetdiskSession(platform=self.platform, share_id=page.share_url, title=page.title,
                              pwd=pwd, state={"page": page})

    def list(self, session: NetdiskSession, dir_id: str = "") -> list[NetdiskFile]:
        page = self._pages.get(session.share_id) or session.state.get("page")
        if page is None:
            raise PermanentError("蓝奏分享会话已失效，请重新解析")
        if not page.is_folder:
            return [NetdiskFile(fid=page.share_url, name=page.title, size=page.display_size, token=page.share_url)]
        return self._list_folder(page, session.pwd)

    def download_link(self, session: NetdiskSession, file: NetdiskFile) -> NetdiskLink:
        page = self._pages.get(file.token)
        if page is None or page.is_folder:
            page = self._resolve_page(file.token)
            self._pages[page.share_url] = page
        return self._link(page, file, session.pwd if page.needs_pwd else "")

    # ---------------------------------------------------------------- share page
    def _resolve_page(self, url: str) -> _Page:
        normalized = normalize(url)
        html = self._fetch_share(normalized)
        host = urlsplit(normalized).hostname or ""
        origin = f"https://{host}"
        needs_pwd = any(marker in html for marker in _PWD_MARKERS)
        is_folder = any(marker in html for marker in ("filemoreajax", 'class="filemore"', "file_more"))
        params = None
        if is_folder:
            lx = js_var(html, "lx") or js_var_raw(html, "lx")
            t = js_var(html, "t") or indirect_var(html, "t")
            k = js_var(html, "k") or indirect_var(html, "k")
            if lx and t and k:
                fid = (js_var(html, "fid") or js_var_raw(html, "fid")
                       or urlsplit(normalized).path.rstrip("/").rsplit("/", 1)[-1])
                params = (lx, fid, t, k)
        size_match = _SIZE_RX.search(html)
        return _Page(normalized, origin, extract_title(html) or "蓝奏分享", is_folder, needs_pwd, html, params,
                     parse_display_size(size_match.group(1)) if size_match else 0)

    def _fetch_share(self, start: str) -> str:
        current, challenged = start, set()
        for _ in range(8):
            host = urlsplit(current).hostname or ""
            if not is_lanzou_host(host):
                raise PermanentError("蓝奏分享链接无效")
            result = self.http.get(current, headers={"User-Agent": LANZOU_UA, "Referer": current})
            if result.is_redirect():
                current = urljoin(current, result.location)
                continue
            body = result.text
            cookie = challenge_cookie(body)
            if cookie:
                if host in challenged:
                    raise NetdiskVerifyRequired("蓝奏需要进一步验证，请稍后重试")
                challenged.add(host)
                self.http.set_cookie(host, "acw_sc__v2", cookie)
                continue
            if "文件取消分享了" in body or "文件已取消" in body or ("不存在" in body and "filemore" not in body):
                raise PermanentError("蓝奏文件已取消分享或不存在")
            if "请求过于频繁" in body:
                raise RateLimitedError("蓝奏请求过于频繁，请稍后再试")
            return body
        raise PermanentError("蓝奏页面跳转次数过多，请重新解析")

    def _xhr_headers(self, referer: str, origin: str) -> dict:
        return {"User-Agent": LANZOU_UA, "Referer": referer, "Origin": origin,
                "X-Requested-With": "XMLHttpRequest"}

    # ---------------------------------------------------------------- folder listing
    def _list_folder(self, page: _Page, pwd: str) -> list[NetdiskFile]:
        if page.folder_params is None:
            raise PermanentError("蓝奏分享分页异常，请重试")
        lx, fid, t, k = page.folder_params
        uid = js_var(page.html, "uid") or ""
        files: list[NetdiskFile] = []
        seen: set[str] = set()
        pg, retries = 1, 0
        while pg <= _MAX_PAGES:
            fields = [("lx", lx), ("fid", fid), ("uid", uid), ("pg", str(pg)), ("rep", "0"),
                      ("t", t), ("k", k), ("up", "1"), ("vip", "0"), ("webfoldersign", ""), ("pwd", pwd)]
            try:
                result = self.http.post_form(page.origin + "/filemoreajax.php", fields,
                                             headers=self._xhr_headers(page.share_url, page.origin))
                data = result.json()
            except (TransientError, ValueError):
                retries += 1
                if retries > 2:
                    raise RateLimitedError("蓝奏请求过于频繁，请稍后再试") from None
                self.http.sleep(0.4)
                continue
            zt = data.get("zt")
            if zt == 2:
                return files
            if zt == 3:
                raise NetdiskPasswordRequired("蓝奏提取码错误，请检查后重新解析")
            if zt == 4:
                retries += 1
                if retries > 3:
                    raise RateLimitedError("蓝奏请求过于频繁，请稍后再试")
                self.http.sleep(1.2)
                continue
            if zt != 1:
                info = str(data.get("info") or "")
                raise PermanentError(f"蓝奏：{info}" if info else "蓝奏解析失败，请确认分享链接和提取码后重试")
            items = data.get("text") or []
            if not items:
                break
            added = 0
            for item in items:
                item_id = str(item.get("id") or "")
                if not item_id or item_id in seen:
                    continue
                seen.add(item_id)
                files.append(NetdiskFile(
                    fid=item_id, name=str(item.get("name_all") or item.get("name") or ""),
                    size=parse_display_size(str(item.get("size") or "")),
                    token=f"{page.origin}/{item_id}", modified=str(item.get("time") or "")))
                added += 1
            if added == 0:
                break
            pg += 1
            retries = 0
            self.http.sleep(0.3)
        return files

    # ---------------------------------------------------------------- direct link
    def _link(self, page: _Page, file: NetdiskFile, pwd: str) -> NetdiskLink:
        html = page.html
        iframe = _IFRAME_RX.search(html)
        if iframe:
            src = urljoin(page.origin + "/", iframe.group(1))
            if (urlsplit(src).hostname or "").lower() != (urlsplit(page.share_url).hostname or "").lower():
                raise PermanentError("蓝奏下载页面地址异常，请检查分享链接")
            html = self.http.get(src, headers={"User-Agent": LANZOU_UA, "Referer": page.share_url}).text
        file_id_match = _FILE_ID_RX.search(html) or _FILE_ID_FALLBACK_RX.search(html)
        if not file_id_match:
            raise PermanentError("蓝奏解析失败，请确认分享链接和提取码后重试")
        ajax = ajax_url(html, page.origin, file_id_match.group(1), bool(pwd))
        sign = (js_var(html, "wp_sign") or js_var(html, "skdklds") or js_var(html, "sign")
                or input_value(html, "sign") or object_sign(html))
        if not sign:
            raise PermanentError("蓝奏分享页缺少下载参数，请重新解析")
        fields = [("action", "downprocess"), ("sign", sign)]
        if pwd:
            fields += [("p", pwd), ("kd", "1")]
        else:
            key = js_var(html, "ajaxdata") or js_var(html, "websignkey") or input_value(html, "websignkey") or ""
            fields += [("signs", js_var(html, "signs") or key), ("websignkey", key),
                       ("websign", js_var(html, "websign") or ""), ("kd", js_var_raw(html, "kdns") or "1"), ("ves", "1")]
        result = self.http.post_form(ajax, fields, headers=self._xhr_headers(page.share_url, page.origin))
        if result.status == 429:
            raise RateLimitedError("蓝奏请求过于频繁，请稍后再试")
        try:
            data = result.json()
        except ValueError:
            if result.text.lstrip().startswith("<"):
                raise NetdiskVerifyRequired("蓝奏返回了验证页面，请稍后重试") from None
            raise TransientError(f"蓝奏解析服务响应异常（HTTP {result.status}），请稍后重试") from None
        validate_ajax(data)
        dom, rel = str(data.get("dom") or ""), str(data.get("url") or "")
        dom_host = urlsplit(dom).hostname or ""
        if not dom or not rel or rel.startswith("/") or "://" in rel or not dom_host:
            raise PermanentError("蓝奏解析失败，请确认分享链接和提取码后重试")
        final_url, size = self._probe(f"https://{dom_host}/file/{rel}", page.origin)
        node_host = urlsplit(final_url).hostname or ""
        name = file.name or str(data.get("inf") or "") or page.title
        return NetdiskLink(url=final_url, name=name, size=size or file.size,
                           headers={"User-Agent": LANZOU_UA, "Referer": f"https://{node_host}/", "Cookie": "down_ip=1"})

    def _probe(self, jump: str, share_origin: str) -> tuple[str, int]:
        url, visited, challenged, confirmed = jump, set(), set(), set()
        for _ in range(8):
            host = urlsplit(url).hostname or ""
            if not host:
                raise TransientError("蓝奏下载地址暂时不可用，请稍后重试")
            if url in visited:
                raise PermanentError("蓝奏下载地址循环跳转，请重新解析")
            visited.add(url)
            self.http.set_cookie(host, "down_ip", "1")
            result = self.http.head(url, headers={"User-Agent": LANZOU_UA, "Referer": share_origin + "/"})
            if result.is_redirect():
                url = urljoin(url, result.location)
                continue
            if result.status in (200, 206):
                if "text/html" in result.header("Content-Type"):
                    body = self.http.get(url, headers={"User-Agent": LANZOU_UA,
                                                       "Referer": share_origin + "/"}).text
                    cookie = challenge_cookie(body)
                    if cookie:
                        if host in challenged:
                            raise NetdiskVerifyRequired("蓝奏需要进一步验证，请稍后重试")
                        challenged.add(host)
                        self.http.set_cookie(host, "acw_sc__v2", cookie)
                        visited.discard(url)
                        continue
                    if "验证并下载" in body and host not in confirmed:
                        confirmed.add(host)
                        nxt = self._submit_verify(url, body)
                        if nxt:
                            url = nxt
                            continue
                    raise NetdiskVerifyRequired("蓝奏返回的是验证页面，请稍后重试")
                size = _total_size(result)
                if size <= 0:
                    size = self._range_probe(url, share_origin)
                return url, size
            if result.status in (403, 404, 410):
                raise PermanentError("蓝奏下载地址已失效，请稍后重新解析")
            if result.status == 429:
                raise RateLimitedError("蓝奏下载请求过于频繁，请稍后再试")
            size = self._range_probe(url, share_origin)
            if size > 0:
                return url, size
            raise TransientError("蓝奏下载地址暂时不可用，请稍后重试")
        raise TransientError("蓝奏下载地址暂时不可用，请稍后重试")

    def _range_probe(self, url: str, share_origin: str) -> int:
        """One bounded ``Range: bytes=0-0`` GET for the total length; media bytes never pile up here."""
        try:
            result = self.http.get(url, headers={"User-Agent": LANZOU_UA, "Referer": share_origin + "/",
                                                 "Range": "bytes=0-0"}, max_bytes=64 * 1024)
        except TransientError:
            return 0
        return _total_size(result)

    def _submit_verify(self, node_url: str, html: str) -> str:
        """The timed 「验证并下载」 confirmation (a fixed 2s wait + form POST, not a captcha)."""
        host = urlsplit(node_url).hostname or ""
        block = next((m.group(1) for m in _DATA_BLOCK_RX.finditer(html)
                      if "'file'" in m.group(1) or '"file"' in m.group(1)), "")
        file_v = sign_v = ""
        if block:
            file_match = re.search(r"['\"]?file['\"]?\s*:\s*['\"]([^'\"]+)['\"]", block)
            sign_match = re.search(r"['\"]?sign['\"]?\s*:\s*['\"]([^'\"]+)['\"]", block)
            file_v = file_match.group(1) if file_match else ""
            sign_v = sign_match.group(1) if sign_match else ""
        if not file_v:
            fallback = re.search(r"name=[\"']file[\"'][^>]*value=[\"']([^\"']+)[\"']", html)
            file_v = fallback.group(1) if fallback else ""
        if not sign_v:
            sign_v = js_var(html, "sign") or input_value(html, "sign") or ""
        if not file_v or not sign_v:
            return ""
        self.http.sleep(2.0)
        result = self.http.post_form(urljoin(node_url, "ajax.php"),
                                     [("file", file_v), ("el", "2"), ("sign", sign_v)],
                                     headers=self._xhr_headers(node_url, f"https://{host}"))
        try:
            data = result.json()
        except ValueError:
            raise NetdiskVerifyRequired("蓝奏需要进一步验证，请稍后重试") from None
        nxt = str(data.get("url") or "")
        if nxt == "?SignError":
            raise PermanentError("蓝奏下载验证已过期，请重新解析")
        if data.get("zt") != 1 or not nxt:
            raise NetdiskVerifyRequired(nxt or "蓝奏需要进一步验证，请稍后重试")
        return urljoin(node_url, nxt)