"""123 云盘分享解析（P3c）：匿名列目录 + 登录态 CRC32 签名取直链。

``/b/api/share/get`` lists a share anonymously (a Dart UA, no signature, no Bearer); the
direct link needs a logged-in Bearer JWT plus the ``auth-key``/``auth-value`` CRC32 signature
headers on ``/b/api/share/download/info`` (platform android / app-version 39).  The answered
``DownloadURL`` may be Base64-wrapped (the whole string, or ``download-v2?params=``) and may
point at an ``auto_redirect=0`` hop that answers a small ``redirect_url`` JSON instead of
file bytes -- probed with a 1-byte Range so a real stream is never pulled into memory.

Original implementation; only protocol facts (endpoints, field names, the sign table and the
signature recipe) come from static reading of an AGPL-3.0 reference -- no code is ported.
Nothing here bypasses a risk control or a human verification: the server's refusals surface
as the matching engine errors.  The Bearer token is handed in by the engine from the
credential center; this resolver stores no credential of its own.
"""
from __future__ import annotations

import base64
import re
import secrets
import time
import zlib
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import quote, unquote, urlsplit

from ..core.errors import (
    EngineError, NeedLoginError, PermanentError, RateLimitedError, TransientError, UnsupportedError,
)
from .netdisk import (
    HttpResult, NetdiskFile, NetdiskHttp, NetdiskLink, NetdiskPasswordRequired, NetdiskResolver,
    NetdiskSession, pwd_from_query,
)

API_BASE = "https://yun.123pan.cn"
DOWNLOAD_BASE = "https://www.123865.com"
SHARE_PATH = "/b/api/share/get"
DOWNLOAD_PATH = "/b/api/share/download/info"

WEB_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
          "Chrome/127.0.0.0 Safari/537.36")
DART_UA = "Dart/3.12 (dart:io)"
REFERER = "https://yun.123pan.cn/"
DOWNLOAD_HEADERS = {"User-Agent": DART_UA, "Referer": REFERER}

# 数字 0-9 的替换表（签名第一步：UTC「ts+16h」的 yyyyMMddHHmm 逐位映射）
SIGN_TABLE = "adefghlmyijnopkqrstubcvwsz"
_SIGN_OFFSET = 57600                       # 16h, the site's own clock skew
MAX_LIST_PAGES = 100
REDIRECT_HOPS = 5
PROBE_BYTES = 8192
PAGE_PAUSE = 0.2

_SHARE_RE = re.compile(r"/(?:s|123pan)/([A-Za-z0-9]+-[A-Za-z0-9]+)")


def share_id_of(url: str) -> str:
    """The share key of a ``/s/<key>`` URL (www.123pan.com / 123pan.cn / 123684.com /
    123865.com), or of ``share.123pan.cn/123pan/<key>``; '' when the path carries none."""
    try:
        path = urlsplit(str(url or "")).path
    except ValueError:
        return ""
    match = _SHARE_RE.search(path)
    return match.group(1) if match else ""


def folder_id_of(url: str) -> str:
    """Extract explicit subfolder fid from `?parentFileId=` / `?fid=` / `#/.../folder/<fid>` if present."""
    from urllib.parse import parse_qs

    try:
        sp = urlsplit(str(url or ""))
    except ValueError:
        return ""
    q = parse_qs(sp.query)
    for k in ("parentFileId", "ParentFileId", "fid", "folderId"):
        val = (q.get(k) or [""])[0].strip()
        if val and val != "0":
            return val
    m = re.search(r"/folder/([A-Za-z0-9_-]+)", sp.path + "#" + (sp.fragment or ""))
    return m.group(1) if m else ""


def _crc32_hex(text: str) -> str:
    return f"{zlib.crc32(text.encode('utf-8')) & 0xFFFFFFFF:08x}"


def sign(path: str, ts: Optional[int] = None, random: Optional[int] = None) -> tuple[str, str]:
    """The (auth-key, auth-value) pair of one request path.  auth-key is the CRC32 of the
    sign-table-substituted UTC ``ts+16h`` minute stamp; auth-value is
    ``<ts>-<random>-<crc32(ts|random|path|web|3|auth-key)>`` (the signed platform/version stay
    web/3 even when the headers say android).  ``path`` must equal the request path verbatim."""
    if ts is None:
        ts = int(time.time())
    if random is None:
        random = secrets.randbelow(10_000_000)
    stamp = datetime.fromtimestamp(ts + _SIGN_OFFSET, tz=timezone.utc).strftime("%Y%m%d%H%M")
    substituted = "".join(SIGN_TABLE[int(digit)] for digit in stamp)
    auth_key = _crc32_hex(substituted)
    auth_value = f"{ts}-{random}-{_crc32_hex(f'{ts}|{random}|{path}|web|3|{auth_key}')}"
    return auth_key, auth_value


def _int(value) -> int:
    try:
        return int(str(value).strip() or 0)
    except (TypeError, ValueError):
        return 0


def _clean_token(raw: str) -> str:
    """A localStorage value may carry quotes or a ``Bearer `` prefix; keep the bare JWT."""
    token = str(raw or "").strip()
    if len(token) >= 2 and token.startswith('"') and token.endswith('"'):
        token = token[1:-1].strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    return token


def _b64_text(text: str, *, urlsafe: bool = False) -> str:
    """The decoded text when it is a Base64-wrapped http(s) URL; '' otherwise."""
    if not text:
        return ""
    padded = text + "=" * (-len(text) % 4)
    try:
        data = base64.urlsafe_b64decode(padded) if urlsafe else base64.b64decode(padded, validate=True)
        decoded = data.decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return ""
    return decoded if decoded.lower().startswith("http") else ""


def _decode_download_url(raw: str) -> str:
    """Two wraps: the whole string is Base64, or ``download-v2?params=<URL-safe Base64>``;
    anything else is already the URL."""
    text = str(raw or "").strip()
    if "://" not in text:
        return _b64_text(text) or text
    if "params=" in text:
        param = unquote(text.split("params=", 1)[1].split("&", 1)[0])
        decoded = _b64_text(param, urlsafe=True)
        if decoded:
            return decoded
    return text


class Pan123Resolver(NetdiskResolver):
    """The 123 share protocol.  Listing is anonymous; ``download_link`` demands the Bearer
    JWT the engine passes in from the credential center (``token``).  ``loginuuid`` is a
    per-process random device id -- it never takes part in the signature."""

    platform = "pan123"
    supports_guest_download = False

    def __init__(self, http: NetdiskHttp, *, token: str = ""):
        self.http = http
        self.token = _clean_token(token)
        self._login_uuid = secrets.token_hex(16)
        self._etags: dict[str, str] = {}   # fid -> Etag the listing saw (the token keeps S3KeyFlag)

    # ---------------------------------------------------------------- request plumbing
    def _auth_headers(self, path: str, *, platform: str = "web", app_version: str = "3",
                      origin: str = DOWNLOAD_BASE) -> dict:
        auth_key, auth_value = sign(path)
        headers = {"platform": platform, "app-version": app_version,
                   "authorization": f"Bearer {self.token}", "loginuuid": self._login_uuid,
                   "auth-key": auth_key, "auth-value": auth_value,
                   "User-Agent": WEB_UA, "Accept": "application/json, text/plain, */*"}
        if origin:
            headers["Origin"] = origin
            headers["Referer"] = origin.rstrip("/") + "/"
        return headers

    def _data(self, result: HttpResult, fallback: str) -> dict:
        """The ``data`` of a successful answer; every refusal maps to the error it means."""
        if result.status == 429:
            raise RateLimitedError("123 云盘请求过于频繁，请稍后再试")
        try:
            body = result.json()
        except ValueError:
            raise TransientError(f"123 云盘响应解析失败（HTTP {result.status}）") from None
        if not isinstance(body, dict):
            raise TransientError(f"123 云盘响应解析失败（HTTP {result.status}）")
        code = _int(body.get("code")) if "code" in body else -1
        if code == 0:
            data = body.get("data")
            return data if isinstance(data, dict) else {}
        message = str(body.get("message") or "")
        if code == 401:
            raise NeedLoginError("123 云盘登录已失效，请在来源连接重新登录")
        if "密码" in message or "提取码" in message:
            raise NetdiskPasswordRequired(f"123 云盘分享需要正确的提取码：{message}")
        raise TransientError(message or f"{fallback}（code={code}）")

    # ---------------------------------------------------------------- the share protocol
    def open_session(self, url: str, pwd: str = "") -> NetdiskSession:
        key = share_id_of(url)
        if not key:
            raise PermanentError("无法从链接中识别 123 云盘分享 ID")
        pwd = str(pwd or "").strip() or pwd_from_query(url)
        root_dir = folder_id_of(url) or "0"
        files, _ = self._share_page(key, pwd, root_dir, 1, "0")
        title = files[0].name if len(files) == 1 else "123 云盘分享"
        return NetdiskSession(platform=self.platform, share_id=key, title=title, pwd=pwd, root_id=root_dir)

    def list(self, session: NetdiskSession, dir_id: str = "") -> list[NetdiskFile]:
        parent = str(dir_id or "").strip() or str(getattr(session, "root_id", "") or "0")
        out: list[NetdiskFile] = []
        seen: set[str] = set()
        cursor, page = "0", 1
        for _ in range(MAX_LIST_PAGES):
            files, nxt = self._share_page(session.share_id, session.pwd, parent, page, cursor)
            added = 0
            for file in files:
                if file.fid in seen:
                    continue
                seen.add(file.fid)
                out.append(file)
                added += 1
            if not files or nxt == "-1" or added == 0:
                break
            cursor = nxt or "0"
            page += 1
            self.http.sleep(PAGE_PAUSE)
        return out

    def _share_page(self, key: str, pwd: str, parent: str, page: int, cursor: str) -> tuple[list[NetdiskFile], str]:
        # 无提取码时不能传空 SharePwd（服务端会 400）：无码就省略该参数
        pairs = [("limit", "100"), ("next", cursor), ("orderBy", "file_name"), ("orderDirection", "asc"),
                 ("shareKey", key), ("ParentFileId", parent), ("Page", str(page))]
        if pwd:
            pairs.append(("SharePwd", pwd))
        url = API_BASE + SHARE_PATH + "?" + "&".join(f"{k}={quote(str(v), safe='')}" for k, v in pairs)
        data = self._data(self.http.get(url, headers={"User-Agent": DART_UA}), "获取文件列表失败")
        if data.get("Expired"):
            raise PermanentError("123 云盘分享已失效")
        files: list[NetdiskFile] = []
        for item in data.get("InfoList") or []:
            if not isinstance(item, dict):
                continue
            fid = str(item.get("FileId") or "")
            if not fid:
                continue
            self._etags[fid] = str(item.get("Etag") or "")
            files.append(NetdiskFile(fid=fid, name=str(item.get("FileName") or ""),
                                     size=_int(item.get("Size")), is_dir=_int(item.get("Type")) == 1,
                                     token=str(item.get("S3KeyFlag") or ""),
                                     modified=str(item.get("UpdateAt") or "")))
        return files, str(data.get("Next") or "")

    def download_link(self, session: NetdiskSession, file: NetdiskFile) -> NetdiskLink:
        if file.is_dir:
            raise UnsupportedError("文件夹无法直接下载")
        if not self.token:
            raise NeedLoginError("123 云盘下载需要登录，请在来源连接登录账号")
        parts = str(file.token or "").split("|")
        flag = parts[0]
        etag = parts[1] if len(parts) > 1 else self._etags.get(file.fid, "")
        payload = {"ShareKey": session.share_id, "FileID": file.fid, "S3KeyFlag": flag,
                   "Size": file.size, "Etag": etag}
        headers = self._auth_headers(DOWNLOAD_PATH, platform="android", app_version="39", origin=DOWNLOAD_BASE)
        res = self.http.post_json(DOWNLOAD_BASE + DOWNLOAD_PATH, payload, headers=headers)
        retry_int = False
        if str(file.fid).isdigit():
            try:
                parsed = res.json()
            except ValueError:
                parsed = None
            if isinstance(parsed, dict) and "code" in parsed and _int(parsed.get("code")) != 0:
                code = _int(parsed.get("code"))
                msg = str(parsed.get("message") or "").lower()
                if code != 401 and (res.status == 400 or code in (2, 400)
                                    or any(k in msg for k in ("fileid", "unmarshal", "json", "参数", "type"))):
                    retry_int = True
        if retry_int:
            payload_int = dict(payload, FileID=int(file.fid))
            headers = self._auth_headers(DOWNLOAD_PATH, platform="android", app_version="39", origin=DOWNLOAD_BASE)
            res = self.http.post_json(DOWNLOAD_BASE + DOWNLOAD_PATH, payload_int, headers=headers)
        data = self._data(res, "获取下载链接失败")
        raw = str(data.get("DownloadURL") or "")
        if not raw:
            raise TransientError("123 云盘未返回下载链接")
        url = self._follow_redirect(_decode_download_url(raw))
        return NetdiskLink(url=url, name=file.name, size=file.size, headers=dict(DOWNLOAD_HEADERS))

    def _follow_redirect(self, url: str) -> str:
        """``auto_redirect=0`` answers a small redirect_url JSON, possibly over several hops;
        a 1-byte Range keeps a real file stream out of memory.  Any unreadable hop keeps the
        current URL (the downloader may still succeed with it)."""
        current = url
        for _ in range(REDIRECT_HOPS):
            if "auto_redirect=0" not in current:
                return current
            try:
                result = self.http.get(current, headers={**DOWNLOAD_HEADERS, "Range": "bytes=0-0"},
                                       max_bytes=PROBE_BYTES)
                body = result.json()
                data = body.get("data") if isinstance(body, dict) else None
                nxt = str(data.get("redirect_url") or "") if isinstance(data, dict) else ""
            except (EngineError, ValueError):
                return current
            if not nxt:
                return current
            current = nxt
        return current
