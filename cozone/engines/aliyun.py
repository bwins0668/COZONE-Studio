"""阿里云盘分享解析（P3d）：匿名列目录，登录态 Bearer 取直链。

``get_share_by_anonymous`` 取标题与 has_pwd 提示，``get_share_token``（带提取码）换分享令牌，
``adrive/v3/file/list`` 凭 ``x-share-token`` 免登录列目录；下载必须登录：``get_share_link_download_url``
另带 ``Authorization: Bearer <access_token>``。每个请求都带 ``X-Canary`` 客户端标识（不带会被限流）。
分享令牌约 2h 过期（code 4011 / ShareLinkTokenInvalid）：用记下的提取码重新换令牌再试一次；
访问令牌过期（code 4012 / AccessTokenInvalid|Expired）：用 refresh_token 续期（新 refresh_token 回写）再试一次。

Original implementation; only protocol facts (endpoints, field names, header names, the X-Canary
value, the error-code meanings) come from static reading of an AGPL-3.0 reference -- no code is
ported.  Nothing here bypasses a risk control or a human verification: the server's refusals
surface as the matching engine errors.  The access/refresh tokens are handed in by the engine
from the credential center (login_meta); this resolver keeps no credential store of its own.
"""
from __future__ import annotations

import re
from urllib.parse import quote, urlsplit

from ..core.errors import (
    EngineError, NeedLoginError, PermanentError, RateLimitedError, TransientError, UnsupportedError,
)
from .netdisk import (
    HttpResult, NetdiskFile, NetdiskHttp, NetdiskLink, NetdiskPasswordRequired, NetdiskResolver,
    NetdiskSession, pwd_from_query,
)

API_BASE = "https://api.alipan.com"
AUTH_BASE = "https://auth.alipan.com"
WEB_ORIGIN = "https://www.alipan.com"

ANON_PATH = "/adrive/v3/share_link/get_share_by_anonymous"
TOKEN_PATH = "/v2/share_link/get_share_token"
LIST_PATH = "/adrive/v3/file/list"
DOWNLOAD_PATH = "/v2/file/get_share_link_download_url"
AUTH_TOKEN_PATH = "/v2/account/token"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0.0.0 Safari/537.36")
CANARY = "client=web,app=share,version=v2.3.1"      # 分享接口要求的客户端标识（不带会被限流）

LIST_LIMIT = 100
MAX_LIST_PAGES = 200
DOWNLOAD_EXPIRE = 600

_SHARE_RE = re.compile(r"/s/([A-Za-z0-9_-]+)")
_FOLDER_RE = re.compile(r"/s/[A-Za-z0-9_-]+/folder/([A-Za-z0-9_-]+)")


def share_id_of(url: str) -> str:
    """The share id of an ``alipan.com/s/<id>`` / ``aliyundrive.com/s/<id>`` URL ('' when the
    path carries none); a ``/s/<id>/folder/<fid>`` URL still yields ``<id>``."""
    try:
        path = urlsplit(str(url or "")).path
    except ValueError:
        return ""
    match = _SHARE_RE.search(path)
    return match.group(1) if match else ""


def folder_id_of(url: str) -> str:
    """The folder a ``/s/<id>/folder/<fid>`` URL points straight at ('' when there is none)."""
    try:
        path = urlsplit(str(url or "")).path
    except ValueError:
        return ""
    match = _FOLDER_RE.search(path)
    return match.group(1) if match else ""


def _int(value) -> int:
    try:
        return int(str(value).strip() or 0)
    except (TypeError, ValueError):
        return 0


def _code(value) -> str:
    """The wire ``code`` as a string: '' when absent, '4011' for the number, the name for a string."""
    return "" if value is None else str(value).strip()


def _flag(value) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes")
    return bool(value)


def _first_str(data: dict, keys: tuple) -> str:
    for key in keys:
        value = str(data.get(key) or "").strip()
        if value:
            return value
    return ""


class _ShareTokenExpired(TransientError):
    """Internal: the share token expired (4011 / ShareLinkTokenInvalid) -- renew it and retry once."""


class _AccessExpired(NeedLoginError):
    """Internal: the access token expired (4012 / AccessTokenInvalid|Expired) -- renew it and retry once."""


class AliyunResolver(NetdiskResolver):
    """The aliyun share protocol.  Listing is anonymous (only ``x-share-token``); downloading
    demands the Bearer ``access_token`` the engine passes in from the credential center.  All
    traffic rides ``http.session``; the resolver stores no cookie or credential of its own."""

    platform = "aliyun"
    supports_guest_download = False

    def __init__(self, http: NetdiskHttp, *, access_token: str = "", refresh_token: str = ""):
        self.http = http
        self.access_token = str(access_token or "").strip()
        self.refresh_token = str(refresh_token or "").strip()

    # ---------------------------------------------------------------- request plumbing
    def _base_headers(self) -> dict:
        return {"User-Agent": UA, "X-Canary": CANARY, "Origin": WEB_ORIGIN, "Referer": WEB_ORIGIN + "/"}

    def _call(self, path: str, payload: dict, *, share_token: str = "", access: str = "",
              fallback: str = "请求失败") -> dict:
        headers = self._base_headers()
        if share_token:
            headers["x-share-token"] = share_token
        if access:
            headers["Authorization"] = "Bearer " + access
        return self._data(self.http.post_json(API_BASE + path, payload, headers=headers), fallback)

    def _data(self, result: HttpResult, fallback: str) -> dict:
        """A successful answer is the whole JSON body (no ``data`` wrapper); every refusal maps
        to the engine error its code means.  ``code`` may be a name or the number 4011 / 4012."""
        if result.status == 429:
            raise RateLimitedError("阿里云盘请求过于频繁，请稍后再试")
        try:
            body = result.json()
        except ValueError:
            raise TransientError(f"阿里云盘响应解析失败（HTTP {result.status}）") from None
        if not isinstance(body, dict):
            raise TransientError(f"阿里云盘响应解析失败（HTTP {result.status}）")
        code = _code(body.get("code"))
        if 200 <= result.status < 300 and code in ("", "0"):
            return body
        message = str(body.get("message") or "")
        if code in ("4011", "ShareLinkTokenInvalid"):
            raise _ShareTokenExpired("阿里云盘分享令牌已过期")
        if code in ("4012", "AccessTokenInvalid", "AccessTokenExpired"):
            raise _AccessExpired("阿里云盘登录已失效，请重新登录")
        if code in ("InvalidResource.SharePwd", "SharePwdIncorrect"):
            raise NetdiskPasswordRequired("阿里云盘分享提取码错误，请检查后重新解析")
        if code == "ShareLink.Cancelled":
            raise PermanentError("阿里云盘分享已被取消")
        if code == "ShareLink.Expired":
            raise PermanentError("阿里云盘分享已过期")
        if code == "ShareLink.Forbidden":
            raise PermanentError("阿里云盘分享因违规被禁止访问")
        if code == "NotFound.ShareLink":
            raise PermanentError("阿里云盘分享不存在")
        if code == "TooManyRequests":
            raise RateLimitedError("阿里云盘请求过于频繁，请稍后再试")
        if result.status == 403 or code in ("Forbidden", "ShareLinkDownloadNotAllowed", "NoPermission"):
            raise PermanentError(
                message or "阿里云盘拒绝直链下载该分享文件（可能需先转存到个人云盘或检查账号权限）"
            )
        raise TransientError(message or f"阿里云盘{fallback}（HTTP {result.status}）")

    def _share_token(self, session: NetdiskSession) -> str:
        token = str(session.state.get("share_token") or "")
        if not token:
            raise PermanentError("阿里云盘分享会话已失效，请重新解析")
        return token

    def _get_share_token(self, share_id: str, pwd: str) -> str:
        data = self._call(TOKEN_PATH, {"share_id": share_id, "share_pwd": pwd}, fallback="分享令牌获取失败")
        token = str(data.get("share_token") or "")
        if not token:
            raise TransientError("阿里云盘分享令牌获取失败")
        return token

    def _share_call(self, path: str, payload: dict, session: NetdiskSession, *, access: str = "") -> dict:
        """A request carrying the share token; on 4011 the token is re-issued (with the recorded
        code) and the request retried exactly once."""
        token = self._share_token(session)
        try:
            return self._call(path, payload, share_token=token, access=access)
        except _ShareTokenExpired:
            fresh = self._get_share_token(session.share_id, session.pwd)
            session.state["share_token"] = fresh
            return self._call(path, payload, share_token=fresh, access=access)

    # ---------------------------------------------------------------- opening a share
    def open_session(self, url: str, pwd: str = "") -> NetdiskSession:
        share_id = share_id_of(url)
        if not share_id:
            raise PermanentError("无法从链接中识别阿里云盘分享 ID")
        pwd = str(pwd or "").strip() or pwd_from_query(url)
        info = self._anonymous_info(share_id)
        if _flag(info.get("has_pwd")) and not pwd:
            raise NetdiskPasswordRequired("此阿里云盘分享需要提取码，请填写后重新解析")
        token = self._get_share_token(share_id, pwd)
        title = _first_str(info, ("share_name", "share_title", "display_name")) or "阿里云盘分享"
        return NetdiskSession(platform=self.platform, share_id=share_id, title=title, pwd=pwd,
                              root_id=folder_id_of(url) or "root", state={"share_token": token, "pwd": pwd})

    def _anonymous_info(self, share_id: str) -> dict:
        """Title / has_pwd hint, anonymous (no share token, no Bearer); best effort -- the
        authoritative code check is get_share_token, so a refusal here never blocks opening."""
        path = ANON_PATH + "?share_id=" + quote(share_id, safe="")
        try:
            data = self._call(path, {"share_id": share_id}, fallback="分享信息获取失败")
        except EngineError:
            return {}
        return data if isinstance(data, dict) else {}

    # ---------------------------------------------------------------- listing
    def list(self, session: NetdiskSession, dir_id: str = "") -> list[NetdiskFile]:
        parent = str(dir_id or "").strip() or "root"
        out: list[NetdiskFile] = []
        seen: set[str] = set()
        marker = ""
        for _ in range(MAX_LIST_PAGES):
            payload = {"share_id": session.share_id, "parent_file_id": parent, "limit": LIST_LIMIT,
                       "order_by": "name", "order_direction": "ASC", "marker": marker}
            data = self._share_call(LIST_PATH, payload, session)
            items = data.get("items")
            for item in items if isinstance(items, list) else []:
                if not isinstance(item, dict):
                    continue
                fid = str(item.get("file_id") or "")
                if not fid or fid in seen:
                    continue
                seen.add(fid)
                out.append(NetdiskFile(fid=fid, name=str(item.get("name") or ""), size=_int(item.get("size")),
                                       is_dir=str(item.get("type") or "") == "folder",
                                       token=str(item.get("drive_id") or ""),
                                       modified=str(item.get("updated_at") or "")))
            marker = str(data.get("next_marker") or "")
            if not marker:
                break
        return out

    # ---------------------------------------------------------------- download (login only)
    def download_link(self, session: NetdiskSession, file: NetdiskFile) -> NetdiskLink:
        if file.is_dir:
            raise UnsupportedError("文件夹无法直接下载")
        if not self.access_token and self.refresh_token:
            self._renew_access()
        if not self.access_token:
            raise NeedLoginError("阿里云盘分享需要登录后才能下载，请先登录阿里云盘")
        payload = {"file_id": file.fid, "expire_sec": DOWNLOAD_EXPIRE, "share_id": session.share_id}
        if file.token:
            payload["drive_id"] = file.token
        try:
            data = self._share_call(DOWNLOAD_PATH, payload, session, access=self.access_token)
        except _AccessExpired:
            fresh = self._renew_access()
            data = self._share_call(DOWNLOAD_PATH, payload, session, access=fresh)
        url = str(data.get("download_url") or data.get("url") or "")
        if not url:
            raise TransientError("阿里云盘未返回下载地址（该分享可能不允许直接下载，或需先转存到个人云盘）")
        return NetdiskLink(url=url, name=file.name, size=file.size,
                           headers={"User-Agent": UA, "Referer": WEB_ORIGIN + "/"})

    def _renew_access(self) -> str:
        """refresh_token -> a fresh access_token (and a fresh refresh_token, written back);
        without a refresh_token an expired access means the login is gone."""
        if not self.refresh_token:
            raise NeedLoginError("阿里云盘登录已失效，请重新登录")
        result = self.http.post_json(AUTH_BASE + AUTH_TOKEN_PATH,
                                     {"refresh_token": self.refresh_token, "grant_type": "refresh_token"},
                                     headers=self._base_headers())
        if result.status == 429 or result.status >= 500:
            raise TransientError(f"阿里云盘登录续期失败（HTTP {result.status}），请稍后重试")
        try:
            body = result.json()
        except ValueError:
            raise TransientError(f"阿里云盘登录续期失败（HTTP {result.status}）") from None
        access = str(body.get("access_token") or "") if isinstance(body, dict) else ""
        if not (200 <= result.status < 300) or not access:
            raise NeedLoginError("阿里云盘登录已失效，请重新登录")
        self.access_token = access
        renewed = str(body.get("refresh_token") or "")
        if renewed:
            self.refresh_token = renewed
        return access
