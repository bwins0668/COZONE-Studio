"""MediaFire（mediafire.com / mfi.re）公开分享与文件夹解析器。"""
from __future__ import annotations

import base64
import html as _html
import re
from urllib.parse import quote, unquote, urlsplit

from ..core.errors import PermanentError, RateLimitedError, TransientError, UnsupportedError
from .netdisk import NetdiskFile, NetdiskLink, NetdiskResolver, NetdiskSession

_KIND_RE = re.compile(r"/(file|file_premium|download|view|folder)/([A-Za-z0-9]+)")
_DL_BTN_RE = re.compile(r"""<a[^>]+id=["']downloadButton["'][^>]+href=["'](https?://[^"']+)["']""", re.I)
_SCRAMBLED_RE = re.compile(r"""data-scrambled-url=["']([A-Za-z0-9+/=_-]+)["']""", re.I)
_TITLE_RE = re.compile(r"""<div[^>]+class=["'][^"']*dl-btn-label[^"']*["'][^>]*title=["']([^"']+)["']""", re.I)
_META_TITLE_RE = re.compile(r"""<meta[^>]+property=["']og:title["'][^>]+content=["']([^"']+)["']""", re.I)
_DEAD_MARKERS = ("invalid or deleted file", "dangerous file blocked", "file removed for violation", "key you provided for file access was invalid")
WEB_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
)
MF_API = "https://www.mediafire.com/api/1.5"


def parse_mediafire_url(url: str) -> tuple[str, str]:
    """Return ('file'|'folder'|'', key) for a MediaFire URL."""
    try:
        sp = urlsplit(str(url or ""))
    except ValueError:
        return "", ""
    m = _KIND_RE.search(sp.path)
    if m:
        kind = "folder" if m.group(1) == "folder" else "file"
        return kind, m.group(2)
    q = (sp.query or "").strip()
    if q and re.fullmatch(r"[A-Za-z0-9]{10,20}", q):
        return "file", q
    return "", ""


def _int(v) -> int:
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


class MediaFireResolver(NetdiskResolver):
    """MediaFire public single-file page scraper & folder API resolver."""

    platform = "mediafire"

    def _folder_page(self, folder_key: str, content_type: str, chunk: int = 1) -> dict:
        url = (
            f"{MF_API}/folder/get_content.php?folder_key={quote(folder_key, safe='')}"
            f"&content_type={content_type}&chunk={chunk}&chunk_size=100&response_format=json"
        )
        res = self.http.get(url, headers={"User-Agent": WEB_UA, "Accept": "application/json"})
        if res.status == 429:
            raise RateLimitedError("MediaFire 请求过于频繁，请稍后重试")
        data = res.json_or_none() or {}
        resp = data.get("response") if isinstance(data.get("response"), dict) else {}
        if resp.get("result") != "Success":
            msg = str(resp.get("message") or "")
            if "unknown" in msg.lower() or "invalid" in msg.lower():
                raise PermanentError(f"MediaFire 文件夹已失效：{msg}")
            raise TransientError(msg or "获取 MediaFire 目录失败")
        return resp.get("folder_content") if isinstance(resp.get("folder_content"), dict) else {}

    def _scrape_single(self, page_url: str, key: str) -> tuple[str, str, int]:
        target = page_url if page_url.startswith(("http://", "https://")) else f"https://www.mediafire.com/file/{key}/"
        res = self.http.get(target, headers={"User-Agent": WEB_UA})
        if res.status == 404:
            raise PermanentError("MediaFire 分享不存在或已被删除")
        text = res.text
        low = text.lower()
        if any(mk in low for mk in _DEAD_MARKERS):
            raise PermanentError("MediaFire 文件已被删除或链接无效")
        dl_url = ""
        m_scr = _SCRAMBLED_RE.search(text)
        if m_scr:
            try:
                cand = base64.b64decode(m_scr.group(1)).decode("utf-8", "ignore").strip()
                if cand.startswith(("http://", "https://")):
                    dl_url = cand
            except Exception:
                pass
        if not dl_url:
            m_dl = _DL_BTN_RE.search(text)
            if m_dl:
                dl_url = _html.unescape(m_dl.group(1)).strip()
        if not dl_url:
            raise TransientError("未能在 MediaFire 页面解析出直链")
        m_title = _TITLE_RE.search(text) or _META_TITLE_RE.search(text)
        fname = _html.unescape(m_title.group(1)).strip() if m_title else unquote(urlsplit(dl_url).path.rsplit("/", 1)[-1] or f"mediafire_{key}")
        return fname, dl_url, 0

    def open_session(self, url: str, pwd: str = "") -> NetdiskSession:
        kind, key = parse_mediafire_url(url)
        if not key:
            raise PermanentError("无法从链接中识别 MediaFire 文件或目录 Key")
        if kind == "folder":
            return NetdiskSession(
                platform=self.platform,
                share_id=key,
                title=f"MediaFire目录_{key}",
                root_id=key,
                state={"kind": "folder"},
            )
        fname, dl_url, fsize = self._scrape_single(url, key)
        return NetdiskSession(
            platform=self.platform,
            share_id=key,
            title=fname,
            root_id="",
            state={
                "kind": "file",
                "single": NetdiskFile(fid=key, name=fname, size=fsize, is_dir=False, token=dl_url),
            },
        )

    def list(self, session: NetdiskSession, dir_id: str = "") -> list[NetdiskFile]:
        if session.state.get("kind") == "file":
            sfile = session.state.get("single")
            return [sfile] if isinstance(sfile, NetdiskFile) and not dir_id else []
        fk = str(dir_id or "").strip() or str(session.root_id or session.share_id)
        out: list[NetdiskFile] = []
        fc_dirs = self._folder_page(fk, "folders", 1)
        for fd in fc_dirs.get("folders") or ():
            if isinstance(fd, dict) and fd.get("folderkey"):
                out.append(
                    NetdiskFile(
                        fid=str(fd["folderkey"]),
                        name=str(fd.get("name") or fd["folderkey"]),
                        size=0,
                        is_dir=True,
                        modified=str(fd.get("created") or ""),
                    )
                )
        chunk = 1
        while True:
            fc_files = self._folder_page(fk, "files", chunk)
            flist = list(fc_files.get("files") or ())
            for f in flist:
                if isinstance(f, dict) and f.get("quickkey"):
                    qk = str(f["quickkey"])
                    link = ((f.get("links") or {}).get("normal_download")) if isinstance(f.get("links"), dict) else ""
                    out.append(
                        NetdiskFile(
                            fid=qk,
                            name=str(f.get("filename") or qk),
                            size=_int(f.get("size")),
                            is_dir=False,
                            token=str(link or f"https://www.mediafire.com/file/{qk}/"),
                            modified=str(f.get("created") or ""),
                        )
                    )
            if str(fc_files.get("more_chunks") or "").lower() != "yes" or not flist:
                break
            chunk += 1
        return out

    def download_link(self, session: NetdiskSession, file: NetdiskFile) -> NetdiskLink:
        if file.is_dir:
            raise UnsupportedError("文件夹无法直接下载")
        tok = str(file.token or "")
        if "download" in tok and "mediafire.com/file/" not in tok:
            return NetdiskLink(url=tok, name=file.name, size=file.size, headers={"User-Agent": WEB_UA})
        fname, dl_url, _sz = self._scrape_single(tok or f"https://www.mediafire.com/file/{file.fid}/", file.fid)
        return NetdiskLink(
            url=dl_url,
            name=file.name or fname,
            size=file.size,
            headers={"User-Agent": WEB_UA, "Referer": "https://www.mediafire.com/"},
        )
