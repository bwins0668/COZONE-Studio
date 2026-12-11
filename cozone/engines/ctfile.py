"""城通网盘（ctfile）免登录官方免费通道解析：公开分享页 / webapi.ctfile.com → 官方免费直链。

完全免登录、免 VIP，只走城通官方公开免费下载接口（getfile.php / getdir.php / get_file_url.php），
不绕过任何付费会员权限或人机验证码。
"""
from __future__ import annotations

import html
import random
import re
from urllib.parse import quote, urlsplit

from ..core.errors import PermanentError, TransientError, UnsupportedError
from .netdisk import (
    HttpResult,
    NetdiskFile,
    NetdiskHttp,
    NetdiskLink,
    NetdiskPasswordRequired,
    NetdiskResolver,
    NetdiskSession,
    pwd_from_query,
)

CT_API = "https://webapi.ctfile.com"
CT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
)

_SINGLE_RE = re.compile(r"/(?:f|fs|file)/([A-Za-z0-9_-]+)", re.I)
_DIR_RE = re.compile(r"/(?:d|dir)/([A-Za-z0-9_-]+)", re.I)


def parse_ctfile_url(url: str) -> tuple[str, str, str]:
    """Return (kind: 'f'|'d'|'', share_id, origin) from a CtFile share URL."""
    raw = str(url or "").strip()
    if not raw:
        return "", "", ""
    try:
        sp = urlsplit(raw)
    except ValueError:
        return "", "", ""
    origin = f"{sp.scheme or 'https'}://{sp.netloc}" if sp.netloc else "https://url00.ctfile.com"
    m = _SINGLE_RE.search(sp.path)
    if m:
        return "f", m.group(1), origin
    m = _DIR_RE.search(sp.path)
    if m:
        return "d", m.group(1), origin
    return "", "", origin


def _parse_size_text(text: str) -> int:
    s = str(text or "").strip().upper()
    m = re.match(r"([\d.]+)\s*([KMGT]?B?)", s)
    if not m:
        return 0
    val = float(m.group(1))
    unit = m.group(2)
    mult = {"B": 1, "": 1, "K": 1024, "KB": 1024, "M": 1024**2, "MB": 1024**2,
            "G": 1024**3, "GB": 1024**3, "T": 1024**4, "TB": 1024**4}.get(unit, 1)
    return int(val * mult)


def _strip_html(raw: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", str(raw or ""))).strip()


class CtFileResolver(NetdiskResolver):
    """Official login-free public download channel for CtFile shares."""

    platform = "ctfile"
    supports_guest_download = True

    def __init__(self, http: NetdiskHttp):
        self.http = http

    def _headers(self, origin: str) -> dict[str, str]:
        return {
            "User-Agent": CT_UA,
            "Origin": origin,
            "Referer": origin.rstrip("/") + "/",
            "Accept": "application/json, text/plain, */*",
        }

    def _json(self, res: HttpResult) -> dict:
        if res.status not in (200, 401, 404, 503):
            raise TransientError(f"城通网盘接口请求失败（HTTP {res.status}）")
        try:
            data = res.json()
        except ValueError:
            raise TransientError("城通网盘接口响应异常，请稍后重试") from None
        if not isinstance(data, dict):
            raise TransientError("城通网盘接口响应格式异常")
        return data

    def _check_code(self, data: dict, fallback: str) -> None:
        raw_code = data.get("code")
        try:
            code = int(raw_code) if raw_code not in (None, "") else 0
        except (TypeError, ValueError):
            code = 0
        if code == 200:
            return
        msg = str(data.get("message") or data.get("msg") or "").strip()
        if code == 401 or "密码" in msg or "passcode" in msg.lower():
            raise NetdiskPasswordRequired(msg or "该城通分享需要访问密码，请填写提取码")
        if code == 404 or "不存在" in msg or "失效" in msg or "删除" in msg:
            raise PermanentError(msg or "城通网盘分享链接已失效或文件已被删除")
        if code == 503 or "VIP" in msg.upper() or "会员" in msg:
            raise PermanentError(msg or "该城通文件超出免费普通通道限制，请改用浏览器普通下载")
        raise TransientError(msg or f"{fallback}（code={code}）")

    def open_session(self, url: str, pwd: str = "") -> NetdiskSession:
        kind, share_id, origin = parse_ctfile_url(url)
        if not kind or not share_id:
            raise PermanentError("无法识别城通网盘分享链接（需要 /f/ 或 /d/ 路径）")
        code = str(pwd or "").strip() or pwd_from_query(url)
        state = {"kind": kind, "origin": origin}
        if kind == "f":
            info = self._fetch_file_meta(share_id, code, origin)
            fobj = info.get("file") if isinstance(info.get("file"), dict) else info
            title = str(fobj.get("file_name") or "城通网盘文件").strip()
            state["single_meta"] = fobj
            return NetdiskSession(platform=self.platform, share_id=share_id, title=title, pwd=code, root_id="", state=state)
        dinfo = self._fetch_dir_meta(share_id, "", code, origin)
        fobj = dinfo.get("file") if isinstance(dinfo.get("file"), dict) else dinfo
        title = str(fobj.get("folder_name") or "城通网盘文件夹").strip()
        state["dir_meta"] = fobj
        return NetdiskSession(platform=self.platform, share_id=share_id, title=title, pwd=code, root_id="", state=state)

    def _fetch_file_meta(self, file_id: str, passcode: str, origin: str) -> dict:
        r = f"{random.random():.16f}"
        url = (
            f"{CT_API}/getfile.php?path=f&f={quote(file_id, safe='')}"
            f"&passcode={quote(passcode, safe='')}&token=0&r={r}&ref={quote(origin, safe='')}"
        )
        data = self._json(self.http.get(url, headers=self._headers(origin)))
        self._check_code(data, "获取城通文件信息失败")
        return data

    def _fetch_dir_meta(self, dir_id: str, folder_id: str, passcode: str, origin: str) -> dict:
        r = f"{random.random():.16f}"
        url = (
            f"{CT_API}/getdir.php?path=d&d={quote(dir_id, safe='')}"
            f"&folder_id={quote(folder_id, safe='')}&passcode={quote(passcode, safe='')}"
            f"&token=0&r={r}&ref={quote(origin, safe='')}"
        )
        data = self._json(self.http.get(url, headers=self._headers(origin)))
        self._check_code(data, "获取城通目录信息失败")
        return data

    def list(self, session: NetdiskSession, dir_id: str = "") -> list[NetdiskFile]:
        kind = str(session.state.get("kind") or "f")
        origin = str(session.state.get("origin") or "https://url00.ctfile.com")
        if kind == "f":
            meta = session.state.get("single_meta") or {}
            fid = str(meta.get("file_id") or session.share_id)
            name = str(meta.get("file_name") or session.title or "城通文件")
            size = _parse_size_text(str(meta.get("file_size") or ""))
            chk = str(meta.get("file_chk") or "")
            uid = str(meta.get("userid") or "")
            return [NetdiskFile(fid=fid, name=name, size=size, is_dir=False, token=f"{uid}|{fid}|{chk}|{session.share_id}")]

        if not dir_id:
            dmeta = session.state.get("dir_meta") or {}
            list_url = str(dmeta.get("url") or "").strip()
        else:
            raw_dir = self._fetch_dir_meta(session.share_id, dir_id, session.pwd, origin)
            sub_meta = raw_dir.get("file") if isinstance(raw_dir.get("file"), dict) else {}
            list_url = str(sub_meta.get("url") or raw_dir.get("url") or "").strip()
        if not list_url:
            return []
        if list_url.startswith("/"):
            list_url = CT_API + list_url
        res = self.http.get(list_url, headers=self._headers(origin))
        if res.status != 200:
            raise TransientError(f"读取城通目录列表失败（HTTP {res.status}）")
        try:
            table = res.json()
        except ValueError:
            return []
        rows = table.get("aaData") if isinstance(table, dict) else []
        out: list[NetdiskFile] = []
        for row in rows or []:
            if not isinstance(row, list) or len(row) < 3:
                continue
            cell_html = str(row[1])
            name = _strip_html(cell_html)
            size_text = _strip_html(row[2]) if len(row) > 2 else ""
            # Folder link: load_subdir('12345') or /d/...
            m_dir = re.search(r"load_subdir\(['\"]?(\d+)['\"]?\)", cell_html)
            if m_dir:
                out.append(NetdiskFile(fid=m_dir.group(1), name=name or "子文件夹", size=0, is_dir=True))
                continue
            m_file = re.search(r"/(?:f|fs|file)/([A-Za-z0-9_-]+)", cell_html)
            if m_file:
                fslug = m_file.group(1)
                out.append(NetdiskFile(fid=fslug, name=name or fslug, size=_parse_size_text(size_text), is_dir=False, token=f"slug:{fslug}"))
        return out

    def download_link(self, session: NetdiskSession, file: NetdiskFile) -> NetdiskLink:
        if file.is_dir:
            raise UnsupportedError("文件夹无法直接下载")
        origin = str(session.state.get("origin") or "https://url00.ctfile.com")
        tok = str(file.token or "")
        if tok.startswith("slug:") or "|" not in tok:
            slug = tok[5:] if tok.startswith("slug:") else file.fid
            meta_resp = self._fetch_file_meta(slug, session.pwd, origin)
            fobj = meta_resp.get("file") if isinstance(meta_resp.get("file"), dict) else meta_resp
            uid = str(fobj.get("userid") or "")
            fid = str(fobj.get("file_id") or "")
            chk = str(fobj.get("file_chk") or "")
            name = str(fobj.get("file_name") or file.name or "城通文件")
            size = _parse_size_text(str(fobj.get("file_size") or "")) or file.size
        else:
            uid, fid, chk, _slug = tok.split("|", 3)
            name = file.name
            size = file.size
        if not uid or not fid or not chk:
            raise TransientError("城通网盘缺少免费下载校验参数，请稍后重试")
        rd = f"{random.random():.16f}"
        url = (
            f"{CT_API}/get_file_url.php?uid={quote(uid, safe='')}&fid={quote(fid, safe='')}"
            f"&file_chk={quote(chk, safe='')}&app=0&acheck=2&rd={rd}"
        )
        data = self._json(self.http.get(url, headers=self._headers(origin)))
        self._check_code(data, "获取城通免费下载直链失败")
        downurl = str(data.get("downurl") or "").strip()
        if not downurl.startswith(("http://", "https://")):
            raise TransientError("城通网盘未返回有效的免费下载链接")
        return NetdiskLink(
            url=downurl,
            name=name,
            size=size,
            headers={"User-Agent": CT_UA, "Referer": origin.rstrip("/") + "/"},
            cleanup="",
        )
