"""夸克 / UC 网盘分享解析（P3a）：同一套 QuarkFamily JSON 协议，两份配置。

The share token (``stoken``) opens a share, paged detail listings walk it and the download
endpoint yields a CDN direct link.  Guests download small files under a ``__pugs`` visitor
cookie the server binds to the link; a login (``__pus`` in the task session's cookie jar)
lifts the size cap, and quark additionally falls back to a temporary save-into-own-drive copy
when the direct endpoint refuses (the copy is deleted through ``cleanup`` afterwards).  UC
serves videos through a preview endpoint instead.  ``__puus`` expires after ~3h, so a
logged-in resolver renews it proactively -- concurrent callers merge into one refresh.

Original implementation; only protocol facts (endpoints, parameter names, cookie names, the
error-code meanings) come from static reading of an AGPL-3.0 reference -- no code is ported.
Nothing here bypasses a risk control or a human verification: the server's refusals surface
as the matching engine errors.  Login cookies live in the task session only (the credential
center owns them); the guest visitor cookie lives in a private bare session of this resolver.
"""
from __future__ import annotations

import json
import logging
import random
import re
import threading
import time
from dataclasses import dataclass
from typing import Optional
from urllib.parse import quote, urlsplit

import requests

from ..core.errors import (
    EngineError, NeedLoginError, NetworkDownError, PermanentError, RateLimitedError,
    TransientError, UnsupportedError, is_network_down,
)
from ..core.legacy_names import LEGACY_TRANSFER_ROOT, TRANSFER_ROOT
from .netdisk import (
    MAX_PAGE_BYTES, HttpResult, NetdiskFile, NetdiskHttp, NetdiskLink, NetdiskPasswordRequired,
    NetdiskResolver, NetdiskSession, pwd_from_query,
)

_log = logging.getLogger("cozone.quark")

TOKEN_PATH = "/1/clouddrive/share/sharepage/token"
SAVE_PATH = "/1/clouddrive/share/sharepage/save"
PREVIEW_PATH = "/1/clouddrive/share/sharepage/video_preview"
FILE_PATH = "/1/clouddrive/file"
SORT_PATH = "/1/clouddrive/file/sort"
DELETE_PATH = "/1/clouddrive/file/delete"
TASK_PATH = "/1/clouddrive/task"
CONFIG_PATH = "/1/clouddrive/config"

TRANSFER_ROOT_NAME = TRANSFER_ROOT
VIDEO_EXTS = frozenset({"mp4", "mkv", "avi", "mov", "wmv", "flv", "m4v", "ts", "webm",
                        "m2ts", "mpg", "mpeg", "3gp", "rmvb"})
MAX_LIST_PAGES = 100
MAX_SORT_PAGES = 50
TASK_POLLS = 10
TASK_WAIT = 1.0
DEFAULT_REFRESH_INTERVAL = 5400.0        # __puus lives ~3h; renew every 90 minutes

_SHARE_RE = re.compile(r"/s/([A-Za-z0-9_-]+)")
_PUGS_RE = re.compile(r"__pugs=([^;,\s]+)")
_PUUS_RE = re.compile(r"__puus=([^;,\s]+)")
_UA_PREFIX = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
_QUARK_UA = (_UA_PREFIX + "quark-cloud-drive/2.5.20 Chrome/100.0.4896.160 "
             "Electron/18.3.5.12-a038f7b798 Safari/537.36 Channel/pckk_other_ch")
_UC_API_UA = _UA_PREFIX + "Chrome/120.0.0.0 Safari/537.36"
_UC_GUEST_UA = (_UA_PREFIX + "uc-cloud-drive/2.5.20 Chrome/100.0.4896.160 "
                "Electron/18.3.5.4-b478491100 Safari/537.36 Channel/pckk_other_ch")
_UC_SEC_CH_UA = '"Not=A?Brand";v="99", "Chromium";v="100", "Google Chrome";v="100"'


@dataclass(frozen=True)
class QuarkConfig:
    """Every knob that differs between the two family members (``quark()`` / ``uc()``).
    ``list_origin``/``list_referer`` are the web origin except for UC's listing (fast.uc.cn);
    ``download_extra`` joins the download payload (quark's two empty fields)."""
    platform: str
    label: str
    api_base: str
    pr_query: str
    api_ua: str
    guest_ua: str
    web_origin: str
    list_origin: str
    list_referer: str
    token_extra: dict
    listing_path: str
    page_size: int
    download_url: str
    download_extra: dict
    download_origin: bool
    transfer_fallback: bool
    cookie_domain: str
    guest_sec_ch_ua: Optional[str] = None


def quark() -> QuarkConfig:
    """夸克网盘 (pan.quark.cn shares, drive-pc.quark.cn API)."""
    return QuarkConfig(
        platform="quark", label="夸克",
        api_base="https://drive-pc.quark.cn", pr_query="pr=ucpro&fr=pc",
        api_ua=_QUARK_UA, guest_ua=_QUARK_UA, guest_sec_ch_ua=None,
        web_origin="https://pan.quark.cn",
        list_origin="https://pan.quark.cn", list_referer="https://pan.quark.cn/",
        token_extra={"support_visit_limit_private_share": True},
        listing_path="/1/clouddrive/share/sharepage/detail", page_size=100,
        download_url="https://drive-pc.quark.cn/1/clouddrive/file/download?pr=ucpro&fr=pc&sys=win32&ve=3.23.2",
        download_extra={"speedup_session": "", "token": ""},
        download_origin=False, transfer_fallback=True, cookie_domain="quark.cn",
    )


def uc() -> QuarkConfig:
    """UC 网盘 (drive.uc.cn / fast.uc.cn shares, pc-api.uc.cn API)."""
    return QuarkConfig(
        platform="uc", label="UC",
        api_base="https://pc-api.uc.cn", pr_query="pr=UCBrowser&fr=pc",
        api_ua=_UC_API_UA, guest_ua=_UC_GUEST_UA, guest_sec_ch_ua=_UC_SEC_CH_UA,
        web_origin="https://drive.uc.cn",
        list_origin="https://fast.uc.cn", list_referer="https://fast.uc.cn/",
        token_extra={"share_for_transfer": True},
        listing_path="/1/clouddrive/transfer_share/detail", page_size=50,
        download_url="https://pc-api.uc.cn/1/clouddrive/file/download?entry=ft&fr=pc&pr=UCBrowser",
        download_extra={},
        download_origin=True, transfer_fallback=False, cookie_domain="uc.cn",
    )


def share_id_of(url: str) -> str:
    """The pwd_id of a ``/s/<id>`` share URL ('' when the path carries none)."""
    try:
        path = urlsplit(str(url or "")).path
    except ValueError:
        return ""
    match = _SHARE_RE.search(path)
    return match.group(1) if match else ""


def folder_id_of(url: str) -> str:
    """Extract deep subfolder fid from `#/list/share/<fid>[-name]`, `?pdir_fid=`, `?fid=`, or `/folder/<fid>`."""
    from urllib.parse import parse_qs

    try:
        sp = urlsplit(str(url or ""))
    except ValueError:
        return ""
    q = parse_qs(sp.query)
    for k in ("pdir_fid", "fid", "folder_id"):
        val = (q.get(k) or [""])[0].strip()
        if val and val != "0":
            return val
    m_path = re.search(r"/folder/([A-Za-z0-9_-]+)", sp.path)
    if m_path:
        return m_path.group(1)
    frag = str(sp.fragment or "")
    m_frag = re.search(r"/list/share/([^/?]+)", frag)
    if m_frag:
        # Take the deepest segment if multiple folders are listed (/list/share/<fid1>/<fid2>-name)
        tail = frag.split("/list/share/", 1)[1].strip("/").split("/")[-1]
        fid = tail.split("-", 1)[0].strip()
        if fid and re.fullmatch(r"[A-Za-z0-9_]+", fid):
            return fid
    return ""


def is_video_name(name: str) -> bool:
    """True when the file name ends in a video extension (UC's preview path)."""
    parts = str(name or "").rsplit(".", 1)
    return len(parts) == 2 and parts[1].lower() in VIDEO_EXTS


def _int(value) -> int:
    try:
        return int(str(value).strip() or 0)
    except (TypeError, ValueError):
        return 0


def _in_domain(cookie_domain: str, family: str) -> bool:
    """A cookie belongs to the family when its domain is the family domain or a sub-domain."""
    domain = str(cookie_domain or "").lstrip(".").lower()
    return domain == family.lower() or domain.endswith("." + family.lower())


def _is_dir(entry: dict) -> bool:
    return bool(entry.get("dir")) or _int(entry.get("isdir")) == 1


def _entry(entry: dict) -> Optional[NetdiskFile]:
    fid = str(entry.get("fid") or "")
    if not fid:
        return None
    return NetdiskFile(fid=fid, name=str(entry.get("file_name") or entry.get("fname") or ""),
                       size=_int(entry.get("size")), is_dir=_is_dir(entry),
                       token=str(entry.get("share_fid_token") or ""),
                       modified=str(entry.get("updated_at") or ""))


def _first_item(data) -> dict:
    if isinstance(data, list) and data and isinstance(data[0], dict):
        return data[0]
    return {}


class QuarkFamilyResolver(NetdiskResolver):
    """The quark/UC share protocol.  Logged-in API traffic rides ``http.session`` (its jar
    carries the login cookies); guest downloads ride a private bare session whose ``__pugs``
    visitor cookie is cached here and bound to the direct links it answers with."""

    supports_guest_download = True

    def __init__(self, http: NetdiskHttp, config: QuarkConfig, *,
                 refresh_interval: float = DEFAULT_REFRESH_INTERVAL):
        self.http = http
        self.config = config
        self.platform = config.platform
        self.refresh_interval = float(refresh_interval)
        self._parents: dict[str, str] = {}          # fid -> the directory a listing saw it in
        self._refresh_lock = threading.Lock()
        self._last_refresh: Optional[float] = None  # None: renew on the first logged-in call
        self._guest = requests.Session()
        self._guest.trust_env = False
        if http is not None and getattr(http, "session", None) is not None and getattr(http.session, "proxies", None):
            self._guest.proxies = dict(http.session.proxies)
        self._guest.headers["User-Agent"] = config.guest_ua
        self._guest_pugs = ""

    def close(self) -> None:
        """Close the private guest session so preview/probe callers never leak sockets."""
        try:
            self._guest.close()
        except Exception:  # noqa: BLE001
            pass

    # ---------------------------------------------------------------- request plumbing
    def _api(self, path: str) -> str:
        return f"{self.config.api_base}{path}?{self.config.pr_query}"

    def _query(self, pairs: list) -> str:
        return "&".join(f"{key}={quote(str(value), safe='')}" for key, value in pairs)

    def _api_headers(self) -> dict:
        return {"User-Agent": self.config.api_ua}

    def _web_headers(self) -> dict:
        return {**self._api_headers(), "Origin": self.config.web_origin,
                "Referer": self.config.web_origin + "/"}

    def _list_headers(self) -> dict:
        return {**self._api_headers(), "Origin": self.config.list_origin,
                "Referer": self.config.list_referer}

    def _stoken(self, session: NetdiskSession) -> str:
        stoken = str(session.state.get("stoken") or "")
        if not stoken:
            raise PermanentError(f"{self.config.label}分享会话已失效，请重新解析")
        return stoken

    def _data(self, result: HttpResult):
        """The ``data`` of a successful answer (JSON status 200); every refusal maps to the
        engine error its code means (including JSON error bodies returned on HTTP 4xx)."""
        label = self.config.label
        if result.status == 429:
            raise RateLimitedError(f"{label}请求过于频繁，请稍后再试")
        body = None
        try:
            parsed = result.json()
            if isinstance(parsed, dict):
                body = parsed
        except ValueError:
            body = None
        if result.status == 200:
            if body is None:
                raise TransientError(f"{label}接口响应异常，请稍后重试")
            if _int(body.get("status")) == 200:
                return body.get("data")
        elif body is None:
            if result.status == 401:
                raise NeedLoginError("登录态已失效，请重新登录")
            raise TransientError(f"{label}接口请求失败（HTTP {result.status}）")
        message = str(body.get("message") or "")
        code = _int(body.get("code"))
        if code == 14001:
            if "提取码" in message or "密码" in message:
                raise NetdiskPasswordRequired(f"{label}分享提取码错误：{message}")
            raise PermanentError(f"{label}分享失效或提取码错误：{message}")
        if code == 31001 or result.status == 401:
            raise NeedLoginError("登录态已失效，请重新登录")
        if code == 41020:
            raise TransientError("文件令牌已过期，请重新解析分享")
        if code == 23018:
            raise NeedLoginError("超出游客可下载大小上限（夸克约50MB），请先登录")
        if result.status != 200:
            raise TransientError(message or f"{label}接口请求失败（HTTP {result.status}）")
        raise TransientError(message or f"{label}接口返回错误（code={code}）")

    # ---------------------------------------------------------------- login state and renewal
    def _logged_in(self) -> bool:
        return any(cookie.name == "__pus" and _in_domain(cookie.domain, self.config.cookie_domain)
                   for cookie in self.http.session.cookies)

    def _download_headers(self) -> dict:
        headers = {"User-Agent": self.config.api_ua, "Referer": self.config.web_origin + "/"}
        cookie = "; ".join(f"{c.name}={c.value}" for c in self.http.session.cookies
                           if _in_domain(c.domain, self.config.cookie_domain))
        if cookie:
            headers["Cookie"] = cookie
        if self.config.download_origin:
            headers["Origin"] = self.config.web_origin
        return headers

    def _maybe_refresh(self) -> None:
        """Renew ``__puus`` via /config without clearing existing ``__puus`` before success.
        One merged refresh per interval; if refresh fails or returns no new ``__puus``, keep
        existing ``__puus`` intact, log a warning, and do not advance ``_last_refresh``."""
        if not self._logged_in():
            return
        with self._refresh_lock:
            now = time.monotonic()
            if self._last_refresh is not None and now - self._last_refresh < self.refresh_interval:
                return
            jar = self.http.session.cookies
            req_cookie = "; ".join(
                f"{c.name}={c.value}" for c in jar
                if _in_domain(c.domain, self.config.cookie_domain) and c.name != "__puus"
            )
            headers = {
                **self._api_headers(),
                "Origin": self.config.web_origin,
                "Referer": self.config.web_origin + "/",
            }
            if req_cookie:
                headers["Cookie"] = req_cookie
            try:
                result = self.http.get(self._api(CONFIG_PATH), headers=headers)
            except EngineError as exc:
                _log.warning("%s 刷新 __puus 失败，保留原有 Cookie：%s", self.config.label, exc)
                return
            match = _PUUS_RE.search(result.header("Set-Cookie"))
            if result.status != 200 or not match:
                _log.warning("%s 刷新 __puus 未返回新 Cookie（HTTP %s），保留原有 Cookie",
                             self.config.label, result.status)
                return
            new_puus = match.group(1)
            for cookie in list(jar):
                if (cookie.name == "__puus" and _in_domain(cookie.domain, self.config.cookie_domain)
                        and cookie.value != new_puus):
                    jar.clear(cookie.domain, cookie.path, cookie.name)
            if not any(c.name == "__puus" and c.value == new_puus
                       and _in_domain(c.domain, self.config.cookie_domain) for c in jar):
                jar.set("__puus", new_puus, domain="." + self.config.cookie_domain, path="/")
            self._last_refresh = now

    # ---------------------------------------------------------------- the share protocol
    def open_session(self, url: str, pwd: str = "") -> NetdiskSession:
        pwd_id = share_id_of(url)
        if not pwd_id:
            raise PermanentError(f"无法从链接中识别{self.config.label}分享 ID")
        pwd = str(pwd or "").strip() or pwd_from_query(url)
        payload = {"pwd_id": pwd_id, "passcode": pwd, **self.config.token_extra}
        data = self._data(self.http.post_json(self._api(TOKEN_PATH), payload, headers=self._api_headers()))
        data = data if isinstance(data, dict) else {}
        stoken = str(data.get("stoken") or "")
        if not stoken:
            raise TransientError("未获取到分享凭证")
        return NetdiskSession(platform=self.platform, share_id=pwd_id, title=str(data.get("title") or ""),
                              pwd=pwd, root_id=folder_id_of(url) or "0", state={"stoken": stoken})

    def list(self, session: NetdiskSession, dir_id: str = "") -> list[NetdiskFile]:
        stoken = self._stoken(session)
        if self._logged_in():
            self._maybe_refresh()
        folder = str(dir_id or "").strip() or str(getattr(session, "root_id", "") or "0")
        out: list[NetdiskFile] = []
        seen: set[str] = set()
        for page in range(1, MAX_LIST_PAGES + 1):
            result = self.http.get(self._listing_url(session, stoken, folder, page), headers=self._list_headers())
            data = self._data(result)
            data = data if isinstance(data, dict) else {}
            entries = data.get("list")
            if not isinstance(entries, list):
                detail = data.get("detail_info")
                detail = detail if isinstance(detail, dict) else {}
                entries = detail.get("list") if isinstance(detail.get("list"), list) else []
            if not entries:
                break
            added = 0
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                file = _entry(entry)
                if file is None or file.fid in seen:
                    continue
                seen.add(file.fid)
                self._parents[file.fid] = str(entry.get("pdir_fid") or folder)
                out.append(file)
                added += 1
            if added == 0 or len(entries) < self.config.page_size:
                break
        return out

    def _listing_url(self, session: NetdiskSession, stoken: str, folder: str, page: int) -> str:
        size = str(self.config.page_size)
        if self.config.platform == "uc":
            pairs = [("entry", "ft"), ("pwd_id", session.share_id), ("pdir_fid", folder),
                     ("fetch_file_list", "1"), ("passcode", session.pwd), ("_page", str(page)),
                     ("_size", size), ("_fetch_total", "1"), ("_fetch_task", "1"),
                     ("_fetch_share", "1"), ("_sort", ""), ("stoken", stoken)]
        else:
            pairs = [("pwd_id", session.share_id), ("stoken", stoken), ("pdir_fid", folder),
                     ("ver", "2"), ("force", "0"), ("_page", str(page)), ("_size", size),
                     ("_fetch_banner", "0"), ("_fetch_share", "0"), ("fetch_relate_conversation", "0"),
                     ("_fetch_total", "1"), ("_sort", "file_type:asc,file_name:asc")]
        return self._api(self.config.listing_path) + "&" + self._query(pairs)

    def download_link(self, session: NetdiskSession, file: NetdiskFile) -> NetdiskLink:
        if file.is_dir:
            raise UnsupportedError("文件夹无法直接下载")
        self._stoken(session)
        if not self._logged_in():
            return self._guest_link(session, file)
        self._maybe_refresh()
        if self.config.platform == "uc":
            preview = self._video_preview(session, file)
            if preview is not None:
                return preview
        try:
            return self._direct_link(session, file)
        except TransientError:
            if self.config.transfer_fallback:
                try:
                    return self._transfer_download(session, file)
                except TransientError as error:
                    if any(text in str(error) for text in ("剩余空间不足", "容量不足", "空间已满")):
                        try:
                            self.purge_temp_root()
                        except EngineError:
                            pass
                    raise
            raise

    # ---------------------------------------------------------------- direct links
    def _link_payload(self, session: NetdiskSession, file: NetdiskFile) -> dict:
        return {"fids": [file.fid], "fids_token": [file.token], "pwd_id": session.share_id,
                "stoken": self._stoken(session), **self.config.download_extra}

    def _direct_link(self, session: NetdiskSession, file: NetdiskFile) -> NetdiskLink:
        result = self.http.post_json(self.config.download_url, self._link_payload(session, file),
                                     headers=self._api_headers())
        item = _first_item(self._data(result))
        url = str(item.get("download_url") or "")
        if not url:
            raise TransientError(f"{self.config.label}未返回下载地址")
        return NetdiskLink(url=url, name=str(item.get("file_name") or item.get("filename") or file.name),
                           size=_int(item.get("size")) or file.size, headers=self._download_headers())

    def _guest_link(self, session: NetdiskSession, file: NetdiskFile) -> NetdiskLink:
        result = self._guest_fetch(self._link_payload(session, file))
        item = _first_item(self._data(result))
        url = str(item.get("download_url") or "")
        if not url:
            raise TransientError(f"{self.config.label}未返回下载地址")
        headers = {"User-Agent": self.config.guest_ua, "Referer": self.config.web_origin + "/"}
        if self._guest_pugs:
            headers["Cookie"] = f"__pugs={self._guest_pugs}"
        if self.config.guest_sec_ch_ua:
            headers["Sec-Ch-Ua"] = self.config.guest_sec_ch_ua
        if self.config.download_origin:
            headers["Origin"] = self.config.web_origin
        return NetdiskLink(url=url, name=str(item.get("file_name") or item.get("filename") or file.name),
                           size=_int(item.get("size")) or file.size, headers=headers)

    def _guest_fetch(self, payload: dict) -> HttpResult:
        """One bounded POST on the private bare session (no login cookie ever rides it).
        The answer's ``__pugs`` updates the cache; the jar absorbs it as well."""
        headers = {"User-Agent": self.config.guest_ua, "Content-Type": "application/json; charset=utf-8",
                   "Referer": self.config.web_origin + "/"}
        if self.config.guest_sec_ch_ua:
            headers["Sec-Ch-Ua"] = self.config.guest_sec_ch_ua
        if self.config.download_origin:
            headers["Origin"] = self.config.web_origin
        if self._guest_pugs:
            headers["Cookie"] = f"__pugs={self._guest_pugs}"
        self.http.check()
        try:
            response = self._guest.post(self.config.download_url, headers=headers,
                                        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                                        allow_redirects=False, stream=True, timeout=self.http.timeout)
        except requests.RequestException as error:
            if is_network_down(error):
                raise NetworkDownError(f"网络不可用：{error}") from error
            raise TransientError(f"网盘请求失败：{error}") from error
        with response:
            body = bytearray()
            for chunk in response.iter_content(64 * 1024):
                self.http.check()
                body.extend(chunk)
                if len(body) > MAX_PAGE_BYTES:
                    raise TransientError("网盘响应超出大小上限")
        result = HttpResult(response.status_code, dict(response.headers), bytes(body), response.url)
        match = _PUGS_RE.search(result.header("Set-Cookie"))
        if match:
            self._guest_pugs = match.group(1)
        return result

    def _video_preview(self, session: NetdiskSession, file: NetdiskFile) -> Optional[NetdiskLink]:
        """UC's video direct link; any refusal falls back to the ordinary download endpoint."""
        if not is_video_name(file.name):
            return None
        pairs = [("pr", "UCBrowser"), ("fr", "h5"), ("pwd_id", session.share_id),
                 ("stoken", self._stoken(session)), ("fid", file.fid), ("fid_token", file.token)]
        url = self.config.api_base + PREVIEW_PATH + "?" + self._query(pairs)
        try:
            body = self.http.get(url, headers=self._web_headers()).json()
        except (ValueError, EngineError):
            return None
        if not isinstance(body, dict):
            return None
        if _int(body.get("status")) != 200 and _int(body.get("code")) != 0:
            return None
        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        play = data.get("play_info") if isinstance(data.get("play_info"), dict) else {}
        play_url = str(play.get("url") or "")
        if not play_url:
            return None
        size = _int(play.get("size"))
        return NetdiskLink(url=play_url, name=file.name, size=size if size > 0 else file.size,
                           headers=self._download_headers())

    # ---------------------------------------------------------------- quark's transfer fallback
    def _transfer_download(self, session: NetdiskSession, file: NetdiskFile) -> NetdiskLink:
        root = self._transfer_root()
        name = f"tr_{int(time.time() * 1000)}_{random.randint(0, 999999)}"
        subdir = self._mkdir(root, name)
        keep_subdir = False
        try:
            payload = {"pwd_id": session.share_id, "stoken": self._stoken(session),
                       "pdir_fid": self._parents.get(file.fid, "0"), "to_pdir_fid": subdir,
                       "fid_list": [file.fid], "fid_token_list": [file.token], "scene": "link"}
            data = self._data(self.http.post_json(self._api(SAVE_PATH), payload, headers=self._web_headers()))
            task_id = str(data.get("task_id") or "") if isinstance(data, dict) else ""
            if not task_id:
                raise TransientError(f"{self.config.label}转存任务创建失败")
            saved = self._wait_task(task_id)
            result = self.http.post_json(self.config.download_url, {"fids": [saved]}, headers=self._web_headers())
            item = _first_item(self._data(result))
            url = str(item.get("download_url") or "")
            if not url:
                raise TransientError(f"{self.config.label}未返回下载地址")
            keep_subdir = True
            return NetdiskLink(url=url, name=str(item.get("file_name") or item.get("filename") or file.name),
                               size=_int(item.get("size")) or file.size,
                               headers=self._download_headers(), cleanup=subdir)
        finally:
            if not keep_subdir:
                self.cleanup(subdir)

    def _root_directories(self):
        for page in range(1, MAX_SORT_PAGES + 1):
            pairs = [("uc_param_str", ""), ("pdir_fid", "0"), ("_page", str(page)), ("_size", "100"),
                     ("_fetch_total", "1"), ("_fetch_sub_dirs", "0"), ("_sort", "file_type:asc,updated_at:desc")]
            result = self.http.get(self._api(SORT_PATH) + "&" + self._query(pairs), headers=self._web_headers())
            data = self._data(result)
            entries = data.get("list") if isinstance(data, dict) else None
            entries = entries if isinstance(entries, list) else []
            for entry in entries:
                if isinstance(entry, dict) and _is_dir(entry) and entry.get("fid"):
                    yield str(entry.get("file_name") or ""), str(entry["fid"])
            if len(entries) < 100:
                break

    def _transfer_root(self) -> str:
        """Find or create the current temporary-transfer root."""
        for name, fid in self._root_directories():
            if name == TRANSFER_ROOT_NAME:
                return fid
        return self._mkdir("0", TRANSFER_ROOT_NAME)

    def purge_temp_root(self) -> None:
        """Find both exact temporary-transfer roots before deleting either."""
        matching = {fid for name, fid in self._root_directories()
                    if name in (TRANSFER_ROOT_NAME, LEGACY_TRANSFER_ROOT)}
        for fid in sorted(matching):
            self.cleanup(fid)

    def _mkdir(self, parent: str, name: str) -> str:
        payload = {"pdir_fid": parent, "file_name": name, "dir_path": "", "dir_init_lock": False}
        data = self._data(self.http.post_json(self._api(FILE_PATH), payload, headers=self._web_headers()))
        fid = str(data.get("fid") or "") if isinstance(data, dict) else ""
        if not fid:
            raise TransientError(f"{self.config.label}临时目录创建失败")
        return fid

    def _wait_task(self, task_id: str) -> str:
        url = self._api(TASK_PATH) + "&task_id=" + quote(task_id, safe="") + "&retry_index=0"
        for attempt in range(TASK_POLLS):
            if attempt:
                self.http.sleep(TASK_WAIT)
            data = self._data(self.http.get(url, headers=self._web_headers()))
            data = data if isinstance(data, dict) else {}
            done = (_int(data.get("finished_at")) > 0 or _int(data.get("status")) == 2
                    or _int(data.get("task_status")) == 2)
            if done:
                save_as = data.get("save_as") if isinstance(data.get("save_as"), dict) else {}
                fids = save_as.get("save_as_top_fids")
                if isinstance(fids, list) and fids:
                    return str(fids[0])
                raise TransientError(f"{self.config.label}转存结果缺少文件标识")
        raise TransientError(f"{self.config.label}转存任务超时，请稍后重试")

    def cleanup(self, token: str) -> None:
        """Delete a temporary transfer copy (also on cancel paths); a failure never masks the download result."""
        if not token:
            return
        url = self._api(DELETE_PATH) + "&uc_param_str="
        headers = {**self._web_headers(), "Content-Type": "application/json; charset=utf-8"}
        payload = json.dumps({"action_type": 2, "filelist": [token], "exclude_fids": []},
                             ensure_ascii=False).encode("utf-8")
        try:
            response = self.http.session.request(
                "POST", url, headers=headers, data=payload,
                allow_redirects=False, stream=True, timeout=self.http.timeout,
            )
        except Exception:  # noqa: BLE001 - cleanup never masks the download result
            return
        with response:
            pass
