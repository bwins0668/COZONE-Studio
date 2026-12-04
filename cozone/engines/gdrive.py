"""Google Drive（drive.google.com）公开分享单文件与公开文件夹解析器（支持大文件确认表单）。"""
from __future__ import annotations

import html as _html
import re
from urllib.parse import parse_qs, quote, urlencode, urlsplit

from ..core.errors import NeedLoginError, PermanentError, RateLimitedError, UnsupportedError
from .netdisk import NetdiskFile, NetdiskLink, NetdiskResolver, NetdiskSession

_FILE_RE = re.compile(r"/file/d/([A-Za-z0-9_-]+)")
_FOLDER_RE = re.compile(r"/drive/(?:u/\d+/)?folders/([A-Za-z0-9_-]+)")
_FORM_ACTION_RE = re.compile(r"""<form[^>]+id=["']download-form["'][^>]+action=["']([^"']+)["']""", re.I)
_INPUT_HIDDEN_RE = re.compile(r"""<input[^>]+type=["']hidden["'][^>]+name=["']([^"']+)["'][^>]+value=["']([^"']*)["']""", re.I)
_UC_NAME_RE = re.compile(r"""<span[^>]+class=["'][^"']*uc-name-size[^"']*["'][^>]*><a[^>]*>([^<]+)</a>""", re.I)
_FOLDER_ITEM_RE = re.compile(r"""data-id=["']([A-Za-z0-9_-]{10,})["'][^>]*>.*?aria-label=["']([^"']+)["']""", re.I | re.S)
WEB_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
)


def parse_gdrive_url(url: str) -> tuple[str, str]:
    """Return ('file'|'folder'|'', ident) for a Google Drive URL."""
    try:
        sp = urlsplit(str(url or ""))
    except ValueError:
        return "", ""
    m_f = _FOLDER_RE.search(sp.path)
    if m_f:
        return "folder", m_f.group(1)
    m_d = _FILE_RE.search(sp.path)
    if m_d:
        return "file", m_d.group(1)
    if sp.path.rstrip("/") in ("/open", "/uc"):
        q = parse_qs(sp.query)
        fid = (q.get("id") or [""])[0].strip()
        if fid and re.fullmatch(r"[A-Za-z0-9_-]+", fid):
            return "file", fid
    return "", ""


class GDriveResolver(NetdiskResolver):
    """Public Google Drive downloader (handles large-file confirm=t/uuid forms & public folders)."""

    platform = "gdrive"

    def _headers(self) -> dict[str, str]:
        return {"User-Agent": WEB_UA, "Referer": "https://drive.google.com/"}

    def _resolve_file_direct(self, fid: str) -> tuple[str, str, int]:
        probe_url = f"https://drive.usercontent.google.com/download?id={quote(fid, safe='')}&export=download"
        res = self.http.get(probe_url, headers=self._headers())
        if res.status == 404:
            raise PermanentError("Google Drive 分享文件不存在或已被删除")
        if res.status in (401, 403):
            raise NeedLoginError("该 Google Drive 文件未设为公开分享或需要登录权限")
        if res.status == 429:
            raise RateLimitedError("Google Drive 下载配额受限或请求过多，请稍后重试")

        ctype = (res.header("Content-Type") or "").lower()
        cd = res.header("Content-Disposition") or ""
        if res.status in (301, 302, 303, 307, 308) and res.location:
            return f"gdrive_{fid}", res.location, 0
        if "text/html" not in ctype:
            fname = f"gdrive_{fid}"
            m_fn = re.search(r"""filename\*?=(?:UTF-8'')?["']?([^"';]+)""", cd, re.I)
            if m_fn:
                from urllib.parse import unquote
                fname = unquote(m_fn.group(1).strip())
            return fname, probe_url, 0

        body = res.text
        low = body.lower()
        if "accounts.google.com/servicelogin" in (res.url or "").lower() or "you need access" in low:
            raise NeedLoginError("该 Google Drive 文件需要权限认证，请开启公开访问或配置凭据")
        if "too many users have viewed" in low or "quota exceeded" in low:
            raise RateLimitedError("该 Google Drive 文件近期下载配额已用尽")

        m_form = _FORM_ACTION_RE.search(body)
        if m_form:
            action = _html.unescape(m_form.group(1)).strip()
            params = {
                _html.unescape(k): _html.unescape(v)
                for k, v in _INPUT_HIDDEN_RE.findall(body)
            }
            if "id" not in params:
                params["id"] = fid
            dl_url = f"{action}?{urlencode(params)}" if params else action
            m_nm = _UC_NAME_RE.search(body)
            fname = _html.unescape(m_nm.group(1)).strip() if m_nm else f"gdrive_{fid}"
            return fname, dl_url, 0

        # Fallback confirm=t direct URL
        confirm_url = f"https://drive.usercontent.google.com/download?id={quote(fid, safe='')}&export=download&confirm=t"
        return f"gdrive_{fid}", confirm_url, 0

    def open_session(self, url: str, pwd: str = "") -> NetdiskSession:
        kind, ident = parse_gdrive_url(url)
        if not ident:
            raise PermanentError("无法从链接中识别 Google Drive ID")
        if kind == "folder":
            res = self.http.get(f"https://drive.google.com/drive/folders/{quote(ident, safe='')}", headers=self._headers())
            if res.status == 404:
                raise PermanentError("Google Drive 文件夹不存在或已失效")
            html_txt = res.text
            if "accounts.google.com/servicelogin" in (res.url or "").lower():
                raise NeedLoginError("该 Google Drive 文件夹未公开或需要登录权限")
            m_title = re.search(r"<title>([^<]+)</title>", html_txt, re.I)
            title = _html.unescape(m_title.group(1)).split(" - Google", 1)[0].strip() if m_title else f"GDrive_{ident}"
            items: list[NetdiskFile] = []
            seen: set[str] = set()
            for item_id, label in _FOLDER_ITEM_RE.findall(html_txt):
                if item_id == ident or item_id in seen:
                    continue
                seen.add(item_id)
                clean_lbl = _html.unescape(label).strip()
                items.append(
                    NetdiskFile(
                        fid=item_id,
                        name=clean_lbl or item_id,
                        size=0,
                        is_dir="folder" in clean_lbl.lower() and "." not in clean_lbl,
                        token="",
                    )
                )
            return NetdiskSession(
                platform=self.platform,
                share_id=ident,
                title=title or f"GDrive_{ident}",
                root_id=ident,
                state={"kind": "folder", "files": items},
            )

        fname, dl_url, fsize = self._resolve_file_direct(ident)
        return NetdiskSession(
            platform=self.platform,
            share_id=ident,
            title=fname,
            root_id="",
            state={
                "kind": "file",
                "files": [NetdiskFile(fid=ident, name=fname, size=fsize, is_dir=False, token=dl_url)],
            },
        )

    def list(self, session: NetdiskSession, dir_id: str = "") -> list[NetdiskFile]:
        if dir_id and dir_id != session.root_id:
            return []
        return list(session.state.get("files") or ())

    def download_link(self, session: NetdiskSession, file: NetdiskFile) -> NetdiskLink:
        if file.is_dir:
            raise UnsupportedError("请进入具体文件或使用单文件分享链接下载")
        direct = str(file.token or "").strip()
        fname = file.name
        if not direct:
            fname, direct, _ = self._resolve_file_direct(file.fid)
        return NetdiskLink(url=direct, name=fname or file.name, size=file.size, headers=self._headers())
