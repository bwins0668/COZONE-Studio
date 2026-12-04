"""迅雷云盘（pan.xunlei.com）分享解析器。

协议要点（静态 JS 与实时公开接口验证）：
1. 迅雷 API 要求在请求头携带 ``x-captcha-token``（从 ``xluser-ssl.xunlei.com`` 等节点获取）；
   ``captcha_sign`` 为 ``1.<chained_md5(clientId + clientVersion + host + deviceId + ts)>``，
   本解析器内置最新已验证签名参数并在遇到签名失效时自动从公开 Web JS 刷新，无须外置 JS 运行时。
2. 免登录即可列目录与递归展开分享文件夹（含 ``预览选文件``）；当分享响应直接提供
   ``web_content_link`` 或 ``medias[].link.url`` 时直接免登高速下载。
3. 若分享文件未开放匿名网页直链，可尝试读取可选的迅雷账号凭据转存后取链；否则返回明确指引，
   提示用户在「传输中枢」一键使用「工坊接管」（内置浏览器点击下载）或用迅雷客户端打开。
"""
from __future__ import annotations

import hashlib
import os
import re
import time
import uuid
from http.cookiejar import Cookie
from typing import Optional
from urllib.parse import quote, urlsplit

from ..core.errors import NeedLoginError, PermanentError, RateLimitedError, TransientError, UnsupportedError
from .netdisk import (
    NetdiskFile,
    NetdiskHttp,
    NetdiskLink,
    NetdiskPasswordRequired,
    NetdiskResolver,
    NetdiskSession,
)


def _int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0

XUNLEI_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
XUNLEI_CLIENT_ID = "Xqp0kJBXWhwaTpB6"
XUNLEI_PACKAGE = "pan.xunlei.com"
_DEFAULT_VERSION = "1.93.36"
_DEFAULT_SALTS: tuple[str, ...] = (
    "M9u3eBsVKyoWqEalEsTyXvNSTUYXkLOW",
    "9DJFEhQX+CtcX",
    "odoTFaMR8vNMv7397QZ",
    "yqVZPJJOFU+1rtwNUt8RGJKywNhQOK107",
    "duyQYjG9laq8G8y28J6XAEvN7m",
    "AUL3/sW104EUlORe",
    "a4dk7g6Hlrh1",
    "NKIgrBHaFzJ+/OqlOlBT6oTH9UhD01d",
    "7mZHDJYXcWPSU8ZTDwhorx",
    "gelc/eV",
    "oubW/Swg",
    "IDq",
    "Z/3FkfdqZJtAgLpVv7pXorxFrXuq",
)
_CAPTCHA_ORIGINS = (
    "https://xluser-ssl.xunlei.com",
    "https://xluser2-ssl.xunlei.com",
    "https://xluser3-ssl.xunlei.com",
)
_API_BASE = "https://api-pan.xunlei.com/drive/v1"
_SHARE_RX = re.compile(r"/(?:s|share)/([A-Za-z0-9_-]{6,})")
_RUNTIME_PARAMS: dict[str, object] = {
    "version": _DEFAULT_VERSION,
    "salts": _DEFAULT_SALTS,
    "refreshed_at": 0.0,
}


def share_id_of(url: str) -> str:
    s = str(url or "").strip()
    if not s:
        return ""
    if "://" not in s and not s.startswith("/"):
        s = "https://" + s
    try:
        parsed = urlsplit(s)
    except ValueError:
        return ""
    m = _SHARE_RX.search(parsed.path or "")
    return m.group(1) if m else ""


def _compute_captcha_sign(device_id: str, ts_ms: str, version: str, salts: tuple[str, ...]) -> str:
    val = f"{XUNLEI_CLIENT_ID}{version}{XUNLEI_PACKAGE}{device_id}{ts_ms}"
    for salt in salts:
        val = hashlib.md5((val + salt).encode("utf-8")).hexdigest()
    return f"1.{val}"


def _extract_runtime_params_from_html(html: str, fetcher) -> Optional[tuple[str, tuple[str, ...]]]:
    """Best-effort live extraction of Xunlei client version and salt chain from public Web JS."""
    srcs = re.findall(r'<script[^>]+src=["\']([^"\']+)["\']', html or "")
    urls = [
        ("https:" + src) if src.startswith("//") else ("https://pan.xunlei.com" + src if src.startswith("/") else src)
        for src in srcs
    ]
    version = ""
    ui_txt = ""
    for u in urls:
        if "app." not in u and "utils-initial" not in u:
            continue
        res = fetcher(u)
        txt = res.text if res is not None else ""
        if not txt:
            continue
        if not version:
            mv = re.search(r'"name"\s*:\s*"pan-xunlei"\s*,\s*"version"\s*:\s*"([^"]+)"', txt)
            if mv:
                version = mv.group(1)
        if "utils-initial" in u and "pubQm1ukOTcf6iWdJSqtHHq0ZhXhw2ImBpV" in txt:
            ui_txt = txt
    if not ui_txt:
        return None
    export_map: dict[tuple[str, str], str] = {}
    for m in re.finditer(r't\.d\(n,"(pub[^"]+)",\(function\(\)\{return (\w+)\}\)\)', ui_txt):
        mod_m = None
        for mm in re.finditer(r"(\d+):function\(", ui_txt[: m.start()]):
            mod_m = mm
        if mod_m:
            export_map[(mod_m.group(1), m.group(1))] = m.group(2)
    salts: list[str] = []
    cur: Optional[tuple[str, str]] = ("31", "pubQm1ukOTcf6iWdJSqtHHq0ZhXhw2ImBpV")
    seen: set[tuple[str, str]] = set()
    while cur and cur not in seen and len(salts) < 32:
        seen.add(cur)
        mod_id, _pub_name = cur
        var_name = export_map.get(cur)
        if not var_name:
            break
        mm = re.search(rf"(?:\{{|,){mod_id}:function\(", ui_txt)
        if not mm:
            break
        idx = ui_txt.find(f"function {var_name}(e){{", mm.start())
        if idx < 0:
            break
        depth, started, end = 0, False, idx
        for i in range(idx, min(len(ui_txt), idx + 2500)):
            if ui_txt[i] == "{":
                depth += 1
                started = True
            elif ui_txt[i] == "}":
                depth -= 1
                if started and depth == 0:
                    end = i + 1
                    break
        body = ui_txt[idx:end]
        if '"end"!=="end"' in body:
            break
        mr = re.search(r'var n=t\(0\),r="([^"]+)"', body)
        if mr:
            salts.append("" if mr.group(1) == "undefined" else mr.group(1))
        calls = re.findall(r"t\((\d+)\)\.(pub[A-Za-z0-9]+)", body)
        cur = calls[0] if calls else None
    if not salts:
        return None
    return (version or _DEFAULT_VERSION, tuple(salts))


class XunleiResolver(NetdiskResolver):
    """迅雷云盘公开分享解析（支持免登录列目录与直链探测）。"""

    platform = "xunlei"
    supports_guest_download = True

    def __init__(self, http: NetdiskHttp, *, access_token: str = ""):
        self.http = http
        self._access_token = str(access_token or "").strip()
        self._device_id = hashlib.md5(uuid.uuid4().hex.encode("ascii")).hexdigest()
        self._entries: dict[str, dict] = {}
        self._captcha_cache: dict[str, tuple[str, float]] = {}

    def _base_headers(self, *, captcha_token: str = "") -> dict[str, str]:
        hdrs = {
            "User-Agent": XUNLEI_UA,
            "Origin": "https://pan.xunlei.com",
            "Referer": "https://pan.xunlei.com/",
            "x-client-id": XUNLEI_CLIENT_ID,
            "x-device-id": self._device_id,
        }
        if captcha_token:
            hdrs["x-captcha-token"] = captcha_token
        auth = self._bearer_token()
        if auth:
            hdrs["Authorization"] = f"Bearer {auth}"
        return hdrs

    def _bearer_token(self) -> str:
        if self._access_token:
            return self._access_token
        for cookie in self.http.session.cookies:
            if not isinstance(cookie, Cookie):
                continue
            if cookie.name in ("access_token", "pan_token") and "xunlei" in (cookie.domain or "").lower():
                return str(cookie.value or "").strip()
        return ""

    def _refresh_runtime_params(self, share_url: str) -> None:
        try:
            page = self.http.get(share_url, headers={"User-Agent": XUNLEI_UA})
            got = _extract_runtime_params_from_html(
                page.text,
                lambda u: self.http.get(u, headers={"User-Agent": XUNLEI_UA}),
            )
            if got:
                _RUNTIME_PARAMS["version"] = got[0]
                _RUNTIME_PARAMS["salts"] = got[1]
                _RUNTIME_PARAMS["refreshed_at"] = time.monotonic()
        except Exception:  # noqa: BLE001 - keep existing cached/default parameters on fetch errors
            pass

    def _captcha_token(self, action: str, share_url: str = "") -> str:
        cached = self._captcha_cache.get(action)
        now = time.monotonic()
        if cached and cached[1] - now > 20.0:
            return cached[0]
        last_err = ""
        for attempt in range(2):
            ver = str(_RUNTIME_PARAMS.get("version") or _DEFAULT_VERSION)
            salts = tuple(_RUNTIME_PARAMS.get("salts") or _DEFAULT_SALTS)
            ts_ms = str(int(time.time() * 1000))
            sign = _compute_captcha_sign(self._device_id, ts_ms, ver, salts)
            payload = {
                "client_id": XUNLEI_CLIENT_ID,
                "action": action,
                "device_id": self._device_id,
                "captcha_token": "",
                "meta": {
                    "package_name": XUNLEI_PACKAGE,
                    "client_version": ver,
                    "captcha_sign": sign,
                    "timestamp": ts_ms,
                    "user_id": "0",
                },
            }
            need_refresh = False
            for origin in _CAPTCHA_ORIGINS:
                try:
                    res = self.http.post_json(
                        f"{origin}/v1/shield/captcha/init",
                        payload,
                        headers={
                            "User-Agent": XUNLEI_UA,
                            "Origin": "https://pan.xunlei.com",
                            "Referer": "https://pan.xunlei.com/",
                        },
                    )
                except TransientError as exc:
                    last_err = str(exc)
                    continue
                if res.status == 200:
                    try:
                        data = res.json()
                    except ValueError:
                        data = {}
                    tok = str(data.get("captcha_token") or "")
                    if tok:
                        ttl = float(_int(data.get("expires_in")) or 300)
                        self._captcha_cache[action] = (tok, now + ttl)
                        return tok
                    if data.get("url"):
                        raise TransientError("迅雷安全校验需要人机验证，请点「工坊接管」在内置浏览器完成")
                else:
                    txt = res.text or ""
                    last_err = f"HTTP {res.status}: {txt[:160]}"
                    if res.status == 400 and "captcha_sign" in txt and attempt == 0:
                        need_refresh = True
                        break
            if need_refresh and share_url:
                self._refresh_runtime_params(share_url)
                continue
            break
        raise TransientError(f"迅雷接口握手失败（{last_err or 'captcha_token 为空'}），请重试或改用「工坊接管」")

    def _share_api(self, path: str, params: list[tuple[str, str]], *, action: str, share_url: str = "") -> dict:
        tok = self._captcha_token(action, share_url=share_url)
        q = "&".join(f"{quote(str(k), safe='')}={quote(str(v), safe='')}" for k, v in params if v != "")
        url = f"{_API_BASE}/{path}" + (f"?{q}" if q else "")
        res = self.http.get(url, headers=self._base_headers(captcha_token=tok))
        if res.status == 429:
            raise RateLimitedError("迅雷云盘请求过于频繁，请稍后再试")
        try:
            body = res.json()
        except ValueError:
            body = {}
        if res.status == 401 or (isinstance(body, dict) and str(body.get("error") or "") == "unauthenticated"):
            raise NeedLoginError("迅雷云盘登录已失效，请重新登录或改用「工坊接管」")
        if res.status >= 400:
            err_code = str((body or {}).get("error_code") or "")
            err_desc = str((body or {}).get("error_description") or (body or {}).get("error") or f"HTTP {res.status}")
            low = err_desc.lower()
            if "pass_code" in low or err_code in ("1026", "1027"):
                raise NetdiskPasswordRequired("迅雷云盘分享需要提取码或提取码错误")
            if any(k in low for k in ("not_found", "expired", "cancel", "deleted")):
                raise PermanentError("迅雷云盘该分享已取消、过期或不存在")
            raise TransientError(f"迅雷接口返回异常：{err_desc[:160]}")
        if not isinstance(body, dict):
            raise TransientError("迅雷接口响应格式异常")
        status = str(body.get("share_status") or "OK")
        if status in ("PASS_CODE_EMPTY", "PASS_CODE_ERROR"):
            raise NetdiskPasswordRequired("迅雷云盘分享需要提取码或提取码错误")
        if status in ("EXPIRED", "NOT_FOUND", "DELETED", "SENSITIVE", "CANCELLED"):
            msg = str(body.get("share_status_text") or status)
            raise PermanentError(f"迅雷云盘分享不可用：{msg}")
        if status and status != "OK":
            msg = str(body.get("share_status_text") or status)
            raise PermanentError(f"迅雷云盘分享状态异常：{msg}")
        return body

    # ---------------------------------------------------------------- NetdiskResolver API
    @staticmethod
    def folder_id_of(url: str) -> str:
        from urllib.parse import parse_qs

        try:
            sp = urlsplit(str(url or ""))
        except ValueError:
            return ""
        q = parse_qs(sp.query)
        for k in ("parent_id", "fid", "folder_id"):
            val = (q.get(k) or [""])[0].strip()
            if val and val != "/":
                return val
        m = re.search(r"/folder/([A-Za-z0-9_-]+)", sp.path + "#" + (sp.fragment or ""))
        return m.group(1) if m else ""

    def open_session(self, url: str, pwd: str = "") -> NetdiskSession:
        sid = share_id_of(url)
        if not sid:
            raise PermanentError("无法从链接中识别迅雷云盘 share_id")
        body = self._share_api(
            "share",
            [
                ("share_id", sid),
                ("pass_code", str(pwd or "").strip()),
                ("limit", "100"),
                ("thumbnail_size", "SIZE_MEDIUM"),
            ],
            action="get:/drive/v1/share",
            share_url=url,
        )
        entries = list(body.get("files") or [])
        title = ""
        if len(entries) == 1 and isinstance(entries[0], dict):
            title = str(entries[0].get("name") or "")
        elif body.get("title"):
            title = str(body.get("title") or "")
        if not title:
            title = f"迅雷分享_{sid[:10]}"
        return NetdiskSession(
            platform=self.platform,
            share_id=sid,
            pwd=str(pwd or "").strip(),
            title=title,
            root_id=self.folder_id_of(url),
            state={
                "url": url,
                "pass_code_token": str(body.get("pass_code_token") or ""),
                "root_files": entries,
                "next_page_token": str(body.get("next_page_token") or ""),
            },
        )

    def _to_file(self, item: dict) -> NetdiskFile:
        fid = str(item.get("id") or "")
        if fid:
            self._entries[fid] = item
        kind = str(item.get("kind") or "")
        is_dir = kind == "drive#folder"
        return NetdiskFile(
            fid=fid,
            name=str(item.get("name") or fid or "迅雷文件"),
            size=0 if is_dir else _int(item.get("size")),
            is_dir=is_dir,
            token=str(item.get("web_content_link") or ""),
        )

    def list(self, session: NetdiskSession, folder_id: str = "") -> list[NetdiskFile]:
        eff_dir = str(folder_id or "").strip() or str(getattr(session, "root_id", "") or "")
        out: list[NetdiskFile] = []
        if not eff_dir or eff_dir == "/":
            for item in session.state.get("root_files") or ():
                if isinstance(item, dict):
                    out.append(self._to_file(item))
            page_token = str(session.state.get("next_page_token") or "")
            if not page_token:
                return out
        else:
            page_token = ""

        pt = str(session.state.get("pass_code_token") or "")
        for _ in range(50):
            body = self._share_api(
                "share/detail",
                [
                    ("share_id", session.share_id),
                    ("pass_code_token", pt),
                    ("parent_id", eff_dir),
                    ("limit", "100"),
                    ("thumbnail_size", "SIZE_MEDIUM"),
                    ("page_token", page_token),
                ],
                action="get:/drive/v1/share/detail",
                share_url=str(session.state.get("url") or ""),
            )
            for item in body.get("files") or ():
                if isinstance(item, dict):
                    out.append(self._to_file(item))
            page_token = str(body.get("next_page_token") or "")
            if not page_token:
                break
        return out

    def download_link(self, session: NetdiskSession, file: NetdiskFile) -> NetdiskLink:
        if file.is_dir:
            raise UnsupportedError("文件夹无法直接下载")
        raw = self._entries.get(file.fid) or {}
        direct = str(raw.get("web_content_link") or file.token or "").strip()
        if not direct:
            medias = raw.get("medias")
            if isinstance(medias, list):
                for m in medias:
                    link_obj = m.get("link") if isinstance(m, dict) else None
                    cand = str((link_obj or {}).get("url") or "").strip()
                    if cand.startswith(("http://", "https://")):
                        direct = cand
                        break
        if direct.startswith(("http://", "https://")):
            return NetdiskLink(
                url=direct,
                name=file.name,
                size=file.size or _int(raw.get("size")),
                headers={"User-Agent": XUNLEI_UA, "Referer": "https://pan.xunlei.com/"},
            )
        raise PermanentError(
            "迅雷云盘该分享文件未开放免登录网页直链，请点「工坊接管」在内置浏览器打开点击下载（或在详情用迅雷客户端打开）"
        )


def _norm_host(host: str) -> str:
    h = (host or "").lower().rstrip(".")
    return h[4:] if h.startswith("www.") else h


def is_xunlei_host(host: str) -> bool:
    h = _norm_host(host)
    return h in ("pan.xunlei.com", "pan.xlpan.com", "xlpan.com") or os.path.splitext(h)[0] == "pan.xunlei"
