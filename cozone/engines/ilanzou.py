"""蓝奏优享版（ilanzou）匿名分享解析器（v0.47）。

The ilanzou JSON API behind the lanzou family's "优享版" shares: a per-resolver device uuid
(``getUuid``), paged share listings and a redirect probe that yields the CDN direct link.
Anonymous end to end -- no extraction code, no login, no temporary copies.  Original
implementation; only protocol facts (endpoints, parameter names, the AES key, header hints)
come from static reading of an AGPL-3.0 reference, no code is ported.  A 409 access check is
surfaced as :class:`NetdiskVerifyRequired` and never bypassed.

Host dispatch note: ``ilanzou.com`` contains the substring ``lanzou.com``, so
:func:`is_ilanzou_host` must be consulted *before* the lanzou family's own host test.
"""
from __future__ import annotations

import re
import time
from urllib.parse import urlencode, urljoin, urlsplit

from ..core.errors import PermanentError, TransientError, UnsupportedError
from .aes_pure import aes128_encrypt
from .netdisk import (
    NetdiskFile,
    NetdiskHttp,
    NetdiskLink,
    NetdiskResolver,
    NetdiskSession,
    NetdiskVerifyRequired,
)

APIS_BASE = "https://apis.ilanzou.com"
APIX_BASE = "https://apix.ilanzou.com"
WEB_BASE = "https://www.ilanzou.com"

ILANZOU_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
AES_KEY = b"lanZouY-disk-app"          # 16 ASCII bytes, ECB + PKCS#7, lowercase hex output
VERIFY_MSG = "蓝奏优享触发了访问验证，请稍后重试"
DEFAULT_TITLE = "蓝奏云优享版分享"
PAGE_LIMIT = 60
MAX_PAGES = 1000

_HOST_RE = re.compile(r"(?:[a-z0-9-]+\.)*ilanzou\.(?:com|net|org|cn)", re.I)
_UUID_RE = re.compile(r"[A-Za-z0-9_-]{8,128}")
_SHARE_RE = re.compile(r"/s/([A-Za-z0-9_-]+)")


def is_ilanzou_host(host: str) -> bool:
    """True for ilanzou.(com|net|org|cn) and its sub-domains (case-insensitive).  Test this
    before the lanzou family: ``ilanzou.com`` contains ``lanzou.com`` as a substring."""
    return bool(_HOST_RE.fullmatch(str(host or "").strip()))


def aes_hex(plain: str) -> str:
    """AES-128-ECB + PKCS#7 of ``plain`` under the protocol key, as lowercase hex."""
    return aes128_encrypt(plain.encode("utf-8"), AES_KEY).hex()


def query(params: list[tuple]) -> str:
    """Form-encode ``params``, then restore %3A to a literal colon as the web client does."""
    return urlencode(params).replace("%3A", ":")


def _now_ms() -> str:
    return str(int(time.time() * 1000))


def _common_params(uuid: str, *, dev_model: str) -> list[tuple]:
    """The parameter block every API request carries (the redirect probe uses a smaller set)."""
    return [("uuid", uuid), ("devType", "6"), ("devCode", uuid), ("devModel", dev_model),
            ("devVersion", "125"), ("appVersion", ""), ("timestamp", aes_hex(_now_ms()))]


def _json_body(result) -> dict:
    try:
        data = result.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _msg(body: dict) -> str:
    return str(body.get("msg") or body.get("info") or "")


def _int(value) -> int:
    try:
        return int(str(value).strip() or 0)
    except (TypeError, ValueError):
        return 0


def _entry(entry: dict) -> NetdiskFile | None:
    """One listing row: fileType 2 = folder, anything else = file (fileSize is KiB)."""
    modified = str(entry.get("updTime") or entry.get("addTime") or "")
    if str(entry.get("fileType")) == "2":
        ident = str(entry.get("folderId") or "")
        if not ident or ident == "0":
            return None
        return NetdiskFile(fid="d:" + ident, name=str(entry.get("folderName") or ""),
                           is_dir=True, modified=modified)
    ident = str(entry.get("fileId") or "")
    if not ident or ident == "0":
        return None
    return NetdiskFile(fid="f:" + ident, name=str(entry.get("fileName") or ""),
                       size=_int(entry.get("fileSize")) * 1024, modified=modified)


class ILanzouResolver(NetdiskResolver):
    """Anonymous ilanzou share protocol.  ``http.ua`` carries the Chrome UA the engine chose;
    every other browser hint header is added here (the CDN/WAF answers bare clients with an
    empty list).  The device uuid is minted once per resolver instance."""

    platform = "lanzou"                 # one registration key for the whole lanzou family
    supports_guest_download = True

    def __init__(self, http: NetdiskHttp):
        self.http = http
        self._uuid = ""

    # -- request plumbing
    def _headers(self) -> dict:
        headers = {
            "Origin": WEB_BASE,
            "Referer": WEB_BASE + "/",
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9",
            "sec-ch-ua": '"Google Chrome";v="131", "Chromium";v="131", "Not_A Brand";v="24"',
            "sec-ch-ua-mobile": "?0",
            "sec-ch-ua-platform": '"Windows"',
            "sec-fetch-dest": "empty",
            "sec-fetch-mode": "cors",
            "sec-fetch-site": "same-site",
        }
        if not self.http.ua:            # NetdiskHttp sends its own UA when the engine set one
            headers["User-Agent"] = ILANZOU_UA
        return headers

    def _link_headers(self) -> dict:
        return {"User-Agent": self.http.ua or ILANZOU_UA, "Referer": WEB_BASE + "/"}

    def _device_uuid(self) -> str:
        if self._uuid:
            return self._uuid
        params = _common_params("", dev_model="chrome") + [("extra", "2")]
        result = self.http.get(APIS_BASE + "/unproved/getUuid?" + query(params), headers=self._headers())
        if result.status == 409:
            raise NetdiskVerifyRequired(VERIFY_MSG)
        if result.status != 200:
            raise TransientError(f"蓝奏优享设备标识请求失败（HTTP {result.status}）")
        uuid = str(_json_body(result).get("uuid") or "")
        if not _UUID_RE.fullmatch(uuid):
            raise TransientError("蓝奏优享未返回有效设备标识")
        self._uuid = uuid
        return uuid

    # -- the share protocol
    def open_session(self, url: str, pwd: str = "") -> NetdiskSession:
        """优享版 shares have no extraction-code step (``pwd`` is ignored).  One root listing
        validates the share; a lone file entry names the session, anything else keeps the
        default title."""
        match = _SHARE_RE.search(urlsplit(str(url or "")).path)
        if not match:
            raise PermanentError("无法从链接中识别蓝奏优享分享 ID")
        session = NetdiskSession(platform=self.platform, share_id=match.group(1), title=DEFAULT_TITLE)
        entries = self.list(session, session.root_id)
        if len(entries) == 1 and not entries[0].is_dir:
            session.title = entries[0].name
        return session

    def list(self, session: NetdiskSession, dir_id: str = "") -> list[NetdiskFile]:
        uuid = self._device_uuid()
        folder = str(dir_id or "").removeprefix("d:")
        out: list[NetdiskFile] = []
        seen: set[str] = set()
        for page in range(1, MAX_PAGES + 1):
            params = _common_params(uuid, dev_model="Chrome") + [("extra", "2"), ("shareId", session.share_id)]
            if folder and folder != "0":
                params.append(("folderId", folder))
            params += [("offset", str(page)), ("limit", str(PAGE_LIMIT))]
            result = self.http.get(APIX_BASE + "/unproved/share/list?" + query(params), headers=self._headers())
            if result.status == 409:
                raise NetdiskVerifyRequired(VERIFY_MSG)
            if result.status != 200:
                raise TransientError(f"蓝奏优享列表请求失败（HTTP {result.status}）")
            body = _json_body(result)
            if body.get("code") != 200:
                raise TransientError(f"蓝奏优享列表接口错误（code={body.get('code')}）：{_msg(body)}")
            data = body.get("data") if isinstance(body.get("data"), dict) else {}
            entries = data.get("list") or body.get("list") or []
            if not isinstance(entries, list):
                entries = []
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
                out.append(file)
                added += 1
            if added == 0:
                break
            total_page = _int(data.get("totalPage", body.get("totalPage", 0)))
            if total_page > 0:
                if page >= total_page:
                    break
            elif len(entries) < PAGE_LIMIT:
                break
        return out

    def download_link(self, session: NetdiskSession, file: NetdiskFile) -> NetdiskLink:
        if file.is_dir:
            raise UnsupportedError("文件夹无法直接下载")
        uuid = self._device_uuid()
        file_id = str(file.fid or "").removeprefix("f:")
        ts = _now_ms()
        user_id = ""                    # guest: no account, the id half stays empty
        # The redirect probe takes this minimal set, not the full common block.
        params = [("downloadId", aes_hex(f"{file_id}|{user_id}")), ("enable", "1"), ("devType", "6"),
                  ("uuid", uuid), ("timestamp", aes_hex(ts)), ("auth", aes_hex(f"{file_id}|{ts}")),
                  ("shareId", session.share_id)]
        url = APIX_BASE + "/unproved/file/redirect?" + query(params)
        result = self.http.get(url, headers=self._headers())   # redirects are never followed here
        if result.status == 409:
            raise NetdiskVerifyRequired(VERIFY_MSG)
        if result.is_redirect():
            return NetdiskLink(url=urljoin(url, result.location), name=file.name, headers=self._link_headers())
        if result.status != 200:
            raise TransientError(f"蓝奏优享取链请求失败（HTTP {result.status}）")
        body = _json_body(result)
        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        target = str(body.get("url") or data.get("url") or "")
        if not target:
            msg = _msg(body)
            raise TransientError(f"蓝奏优享未返回下载地址：{msg}" if msg
                                 else "蓝奏优享未返回下载地址，请检查文件权限")
        return NetdiskLink(url=target, name=file.name, headers=self._link_headers())