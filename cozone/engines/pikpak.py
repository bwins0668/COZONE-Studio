"""PikPak（mypikpak.com / pikpak.me）分享链接解析器（免登录列目录与直链探测，支持子目录路径）。"""
from __future__ import annotations

import re
from urllib.parse import parse_qs, quote, urlsplit

from ..core.errors import NeedLoginError, PermanentError, RateLimitedError, TransientError, UnsupportedError
from .netdisk import (
    NetdiskFile,
    NetdiskLink,
    NetdiskPasswordRequired,
    NetdiskResolver,
    NetdiskSession,
    pwd_from_query,
)

PIKPAK_API = "https://api-drive.mypikpak.com/drive/v1"
WEB_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
)
_SHARE_RE = re.compile(r"/s/([A-Za-z0-9_-]+)(?:/([A-Za-z0-9_-]+))?")


def share_id_of(url: str) -> str:
    try:
        sp = urlsplit(str(url or ""))
    except ValueError:
        return ""
    m = _SHARE_RE.search(sp.path)
    return m.group(1) if m else ""


def folder_id_of(url: str) -> str:
    try:
        sp = urlsplit(str(url or ""))
    except ValueError:
        return ""
    m = _SHARE_RE.search(sp.path)
    if m and m.group(2):
        return m.group(2)
    q = parse_qs(sp.query)
    return (q.get("parent_id") or q.get("fid") or [""])[0].strip()


def _int(v) -> int:
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


class PikPakResolver(NetdiskResolver):
    """PikPak public share listing & download resolver."""

    platform = "pikpak"

    def _headers(self) -> dict[str, str]:
        return {
            "User-Agent": WEB_UA,
            "Accept": "application/json",
            "Origin": "https://mypikpak.com",
            "Referer": "https://mypikpak.com/",
        }

    def _get(self, endpoint: str, params: list[tuple[str, str]]) -> dict:
        qs = "&".join(f"{quote(k, safe='')}={quote(v, safe='')}" for k, v in params if v != "")
        url = f"{PIKPAK_API}/{endpoint}?{qs}" if qs else f"{PIKPAK_API}/{endpoint}"
        res = self.http.get(url, headers=self._headers())
        if res.status == 429:
            raise RateLimitedError("PikPak 请求过于频繁，请稍后重试")
        if res.status == 404:
            raise PermanentError("PikPak 分享不存在或已被取消")
        data = res.json_or_none()
        if not isinstance(data, dict):
            raise TransientError(f"PikPak 返回格式异常（HTTP {res.status}）")
        if data.get("error"):
            err_code = str(data.get("error_code") or data.get("error") or "")
            desc = str(data.get("error_description") or err_code)
            low = (err_code + " " + desc).lower()
            if "pass_code" in low or "password" in low:
                raise NetdiskPasswordRequired(f"PikPak 分享需要提取码：{desc}")
            if any(k in low for k in ("not_found", "deleted", "expired", "disabled")):
                raise PermanentError(f"PikPak 分享已失效或取消：{desc}")
            raise TransientError(desc)
        status = str(data.get("share_status") or "").upper()
        if status in ("PASS_CODE_EMPTY", "PASS_CODE_ERROR"):
            raise NetdiskPasswordRequired("PikPak 分享需要正确的提取码")
        if status and status != "OK":
            raise PermanentError(f"PikPak 分享不可用：{data.get('share_status_text') or status}")
        return data

    def open_session(self, url: str, pwd: str = "") -> NetdiskSession:
        sid = share_id_of(url)
        if not sid:
            raise PermanentError("无法从链接中识别 PikPak 分享 ID")
        eff_pwd = str(pwd or "").strip() or pwd_from_query(url)
        body = self._get(
            "share",
            [("share_id", sid), ("pass_code", eff_pwd), ("limit", "100"), ("thumbnail_size", "SIZE_MEDIUM")],
        )
        files = list(body.get("files") or ())
        title = str(body.get("title") or "")
        if not title and len(files) == 1 and isinstance(files[0], dict):
            title = str(files[0].get("name") or "")
        return NetdiskSession(
            platform=self.platform,
            share_id=sid,
            title=title or f"PikPak分享_{sid[:10]}",
            pwd=eff_pwd,
            root_id=folder_id_of(url),
            state={
                "pass_code_token": str(body.get("pass_code_token") or ""),
                "root_files": files,
                "next_page_token": str(body.get("next_page_token") or ""),
            },
        )

    def _to_file(self, item: dict) -> NetdiskFile:
        fid = str(item.get("id") or "")
        is_dir = str(item.get("kind") or "") == "drive#folder"
        direct = str(item.get("web_content_link") or "")
        if not direct:
            for m in item.get("medias") or ():
                if isinstance(m, dict):
                    cand = str(((m.get("link") or {}).get("url")) or "").strip()
                    if cand.startswith(("http://", "https://")):
                        direct = cand
                        break
        return NetdiskFile(
            fid=fid,
            name=str(item.get("name") or fid or "PikPak文件"),
            size=0 if is_dir else _int(item.get("size")),
            is_dir=is_dir,
            token=direct,
            modified=str(item.get("modified_time") or ""),
        )

    def list(self, session: NetdiskSession, dir_id: str = "") -> list[NetdiskFile]:
        eff_dir = str(dir_id or "").strip() or str(getattr(session, "root_id", "") or "")
        out: list[NetdiskFile] = []
        if not eff_dir or eff_dir == "/":
            for it in session.state.get("root_files") or ():
                if isinstance(it, dict):
                    out.append(self._to_file(it))
            page_token = str(session.state.get("next_page_token") or "")
            if not page_token:
                return out
        else:
            page_token = ""
        pt = str(session.state.get("pass_code_token") or "")
        for _ in range(50):
            body = self._get(
                "share/detail",
                [
                    ("share_id", session.share_id),
                    ("pass_code_token", pt),
                    ("parent_id", eff_dir),
                    ("limit", "100"),
                    ("page_token", page_token),
                ],
            )
            for it in body.get("files") or ():
                if isinstance(it, dict):
                    out.append(self._to_file(it))
            page_token = str(body.get("next_page_token") or "")
            if not page_token:
                break
        return out

    def download_link(self, session: NetdiskSession, file: NetdiskFile) -> NetdiskLink:
        if file.is_dir:
            raise UnsupportedError("文件夹无法直接下载")
        if file.token and file.token.startswith(("http://", "https://")):
            return NetdiskLink(url=file.token, name=file.name, size=file.size, headers=self._headers())
        pt = str(session.state.get("pass_code_token") or "")
        body = self._get(
            "share/file_info",
            [("share_id", session.share_id), ("pass_code_token", pt), ("file_id", file.fid)],
        )
        finfo = body.get("file_info") if isinstance(body.get("file_info"), dict) else body
        direct = str((finfo or {}).get("web_content_link") or "").strip()
        if not direct:
            for m in (finfo or {}).get("medias") or ():
                if isinstance(m, dict):
                    cand = str(((m.get("link") or {}).get("url")) or "").strip()
                    if cand.startswith(("http://", "https://")):
                        direct = cand
                        break
        if not direct:
            raise NeedLoginError("该 PikPak 文件需要登录后转存下载，或在「工坊接管」内点击下载")
        return NetdiskLink(url=direct, name=file.name, size=file.size, headers=self._headers())
