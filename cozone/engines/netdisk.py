"""Netdisk share resolution: the shared abstraction every netdisk engine builds on (P2 sediment).

One resolver per netdisk family implements ``open_session`` / ``list`` / ``download_link`` /
``cleanup``; the engine walks a share, hands each ``NetdiskLink`` (url + the headers its CDN
requires) to the ordinary ``MediaDownloader`` and calls ``cleanup`` for temporary copies after
the download.  ``NetdiskHttp`` is a small bounded reader over the task's requests session:
pages and JSON only (media bytes never pass through it), manual redirects, cancel-aware pacing.

Original implementation.  Protocol facts (endpoints, fields, header names) come from static
reading of an AGPL-3.0 reference; no code is ported.  Anonymous families keep their session
cookies in the task session only -- no credential storage is created here (login态 goes through
the existing credential center when a later phase needs it).
"""
from __future__ import annotations

import json
import re
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field, replace
from typing import Callable, Optional
from urllib.parse import parse_qs, urljoin, urlsplit

import requests

from ..core.errors import (
    NeedVerifyError, NetworkDownError, PermanentError, TransientError, is_network_down,
)

MAX_PAGE_BYTES = 2 * 1024 * 1024
_PWD_NAMES = ("pwd", "pass", "passcode", "password", "code")
_TEXT_PWD = re.compile(
    r"(?<!解压)(?:提取码|访问码|提取密码|访问密码|提取|密码|口令|pwd|code)\s*(?:为|是)?\s*[：:=\s]\s*([A-Za-z0-9]{3,8})(?![A-Za-z0-9/])",
    re.I,
)
_TEXT_UNPACK_PWD = re.compile(
    r"(?:解压密码|解压口令|解压码|解压缩密码|压缩密码|unpack[_\s-]?pwd|unzip[_\s-]?pwd|archive[_\s-]?pwd)"
    r"(?:(?:[&/·\s]*(?:官网|网址|网站))\s*(?:为|是)?\s*[：:=\s]?\s*([A-Za-z0-9._-]{3,32})"
    r"|\s*(?:为|是)?\s*[：:=\s]\s*([^\s<>\"'，。；！？、】）\]]{2,32}))",
    re.I,
)
_HASH_SHORT_PWD_RE = re.compile(r"#(?:pwd=)?([A-Za-z0-9]{4})$")


@dataclass(frozen=True)
class NetdiskFile:
    """One entry of a share listing.  ``token`` is resolver-specific (a file's own share page,
    a share_fid_token, a drive_id ...); ``size`` 0 = unknown."""
    fid: str
    name: str
    size: int = 0
    is_dir: bool = False
    token: str = ""
    modified: str = ""


@dataclass(frozen=True)
class NetdiskLink:
    """A download-ready direct link.  ``headers`` carries exactly what the CDN demands
    (UA / Referer / Cookie ...); ``cleanup`` names a temporary copy the engine deletes after
    the download ('' = nothing to clean)."""
    url: str
    name: str = ""
    size: int = 0
    headers: dict = field(default_factory=dict)
    cleanup: str = ""
    mirrors: tuple[str, ...] = ()


@dataclass
class NetdiskSession:
    """An opened share.  ``state`` holds resolver-private tokens (stoken / sekey / share_token...)."""
    platform: str
    share_id: str
    title: str = ""
    pwd: str = ""
    root_id: str = ""
    state: dict = field(default_factory=dict)


class NetdiskPasswordRequired(PermanentError):
    """The share needs a (correct) access code; the message tells the user how to supply it."""


class NetdiskVerifyRequired(NeedVerifyError):
    """The site demands a human verification this tool will not solve or bypass (slider / captcha)."""


def pwd_from_query(url: str, names: tuple = _PWD_NAMES) -> str:
    """The access code a share URL carries (?pwd= / ?pass= / ?passcode= / ?password= / #pwd= / #abcd)."""
    try:
        sp = urlsplit(str(url or ""))
        query = parse_qs(sp.query)
    except ValueError:
        return ""
    for name in names:
        for key, values in query.items():
            if key.lower() == name and values and values[0].strip():
                return values[0].strip()
    frag = (sp.fragment or "").strip()
    if frag:
        m = _HASH_SHORT_PWD_RE.match("#" + frag)
        if m and m.group(1).lower() not in ("top", "home", "list", "main"):
            return m.group(1)
    return ""


def text_pwd(text: str) -> str:
    """The access code written in share prose (e.g. '提取码：abcd' or '密码 abcd'); '' when none."""
    match = _TEXT_PWD.search(str(text or ""))
    if not match:
        return ""
    val = match.group(1).strip()
    if val.lower() in ("http", "https", "none", "null", "void"):
        return ""
    return val


def text_unpack_pwd(text: str) -> str:
    """Extract archive unpack password from share prose (e.g. '解压密码：1234' or '解压密码&官网cndsd.com'); '' when none."""
    match = _TEXT_UNPACK_PWD.search(str(text or ""))
    if not match:
        return ""
    val = match.group(1) or match.group(2) or ""
    return val.strip().strip("'\"`")


def make_netdisk_downloader(spec, em, *, session=None, chunks: Optional[int] = None):
    """Create a ``MediaDownloader`` for netdisk CDN links defaulting to single-connection
    (``chunks=1``) so signed CDN direct links are not broken by 4-way Range probe+disconnect storms."""
    from .base import MediaDownloader

    opts = getattr(spec, "options", None)
    want_chunks = 1 if chunks is None else max(1, int(chunks))
    dl_spec = replace(spec, options=replace(opts, chunks=want_chunks)) if opts is not None else spec
    return MediaDownloader(dl_spec, em, session=session)


def token_login_opted_out(spec, platform: str) -> bool:
    """True when the task spec or saved settings explicitly opted out of login (``mode == 'none'``)."""
    c = getattr(spec, "cookies", None)
    if isinstance(c, dict) and str(c.get("mode") or "").strip().lower() == "none":
        return True
    if c is None:
        try:
            from ..core.settings import Settings

            if Settings.load().cookie_choice(platform).mode == "none":
                return True
        except Exception:  # noqa: BLE001
            pass
    return False


def link_refresher(resolver: "NetdiskResolver", share: "NetdiskSession", file: "NetdiskFile",
                   *, cleanups: Optional[list[str]] = None) -> Callable:
    """P7 自动换链：一个文件的刷新钩子，被拒的过期直链重新解析一次新地址（每文件一次由 MediaDownloader 保证）。

    闭包绑定本文件的 resolver/share/file，避免循环变量的迟绑定；新旧总长一致才续传由下载引擎裁决。
    若刷新出的链接附带临时转存清理令牌且传入了 ``cleanups`` 列表，则记录下来供调用方在 finally 中清理；
    若刷新出的链接附带非空 ``headers``（如刷新的 Cookie/__pugs/Referer），返回 ``(url, headers)`` 二元组，
    否则返回纯 ``url`` 字符串以保持对无 headers 替身的兼容。
    """
    def hook():
        fresh = resolver.download_link(share, file)
        cleanup = str(getattr(fresh, "cleanup", "") or "")
        if cleanup and cleanups is not None:
            cleanups.append(cleanup)
        headers = getattr(fresh, "headers", None)
        if isinstance(headers, dict) and headers:
            return fresh.url, dict(headers)
        return fresh.url
    return hook


class NetdiskResolver(ABC):
    """One netdisk family's share protocol.  Implementations are original; only protocol facts
    are shared with the reference.  ``supports_guest_download`` False = listing may be anonymous
    but downloading needs a login of the credential center."""
    platform: str = ""
    supports_guest_download: bool = True

    def __init__(self, http: Optional["NetdiskHttp"] = None) -> None:
        self.http = http

    @abstractmethod
    def open_session(self, url: str, pwd: str = "") -> NetdiskSession:
        """Validate the share (and the code) and return its session; raise NetdiskPasswordRequired
        when a code is missing or wrong."""

    @abstractmethod
    def list(self, session: NetdiskSession, dir_id: str = "") -> list[NetdiskFile]:
        """One directory's entries (folders included); the resolver pages internally."""

    @abstractmethod
    def download_link(self, session: NetdiskSession, file: NetdiskFile) -> NetdiskLink:
        """The direct link of one file plus its required download headers."""

    def cleanup(self, token: str) -> None:
        """Delete a temporary copy after its download; default nothing.  A resolver that must
        clean immediately (the link stays valid afterwards) does so inside download_link and
        returns cleanup=''.  Cleanup failure never masks the download result."""


@dataclass(frozen=True)
class HttpResult:
    """One answered request: status, headers, bounded body, the URL actually requested."""
    status: int
    headers: dict
    body: bytes
    url: str

    def header(self, name: str) -> str:
        low = name.lower()
        for key, value in self.headers.items():
            if key.lower() == low:
                return str(value)
        return ""

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", "replace")

    def json(self):
        return json.loads(self.body.decode("utf-8"))

    def json_or_none(self):
        try:
            return self.json()
        except Exception:
            return None

    @property
    def location(self) -> str:
        return self.header("Location")

    def is_redirect(self) -> bool:
        return 300 <= self.status < 400 and bool(self.location)


class NetdiskHttp:
    """Bounded page/JSON reader over the task session.  Redirects are never followed implicitly:
    the resolver decides (share pages stay on family hosts, a download probe inspects every hop).
    """

    def __init__(self, session: requests.Session, *, check: Optional[Callable] = None,
                 timeout: float = 30.0, ua: str = ""):
        self.session = session
        self.check = check or (lambda: None)
        self.timeout = timeout
        self.ua = ua

    def fetch(self, method: str, url: str, *, headers: Optional[dict] = None, data=None,
              max_bytes: int = MAX_PAGE_BYTES, timeout: Optional[float] = None) -> HttpResult:
        self.check()
        sent = {"User-Agent": self.ua} if self.ua else {}
        if headers:
            sent.update(headers)
        try:
            response = self.session.request(method, url, headers=sent, data=data,
                                            allow_redirects=False, stream=True,
                                            timeout=timeout or self.timeout)
        except requests.RequestException as error:
            if is_network_down(error):
                raise NetworkDownError(f"网络不可用：{error}") from error
            raise TransientError(f"网盘请求失败：{error}") from error
        with response:
            body = bytearray()
            for chunk in response.iter_content(64 * 1024):
                self.check()
                body.extend(chunk)
                if len(body) > max_bytes:
                    raise TransientError("网盘响应超出大小上限")
        return HttpResult(response.status_code, dict(response.headers), bytes(body), response.url)

    def get(self, url: str, **kw) -> HttpResult:
        return self.fetch("GET", url, **kw)

    def head(self, url: str, **kw) -> HttpResult:
        return self.fetch("HEAD", url, **kw)

    def post_form(self, url: str, fields, **kw) -> HttpResult:
        return self.fetch("POST", url, data=fields, **kw)

    def post_json(self, url: str, payload, **kw) -> HttpResult:
        headers = dict(kw.pop("headers", None) or {})
        headers.setdefault("Content-Type", "application/json; charset=utf-8")
        return self.fetch("POST", url, headers=headers, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"), **kw)

    def follow(self, url: str, *, hops: int = 8, host_ok: Optional[Callable] = None,
               headers: Optional[dict] = None) -> HttpResult:
        """GET following 3xx one hop at a time; ``host_ok(host)`` may refuse a foreign host."""
        current = url
        seen = set()
        for _ in range(hops):
            self.check()
            result = self.get(current, headers=headers)
            if not result.is_redirect():
                return result
            if current in seen:
                raise PermanentError("网盘链接循环跳转，请重新解析")
            seen.add(current)
            current = urljoin(current, result.location)
            if host_ok is not None and not host_ok(urlsplit(current).hostname or ""):
                raise PermanentError("网盘链接跳转到了异常地址，请检查分享链接")
        raise PermanentError("网盘链接跳转次数过多，请重新解析")

    def set_cookie(self, host: str, name: str, value: str) -> None:
        self.session.cookies.set(name, value, domain=host, path="/")

    def sleep(self, seconds: float) -> None:
        """Cancel-aware pacing (the site's rate limits are respected, never hammered)."""
        end = time.monotonic() + seconds
        while True:
            self.check()
            remaining = end - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(0.2, remaining))


def collect_netdisk_files(resolver, session: NetdiskSession, em, *, max_depth: int = 12, max_files: int = 2000) -> list[NetdiskFile]:
    """Depth-first traverse folders from ``session.root_id`` (capped safely against cycles)."""
    root_dir = str(getattr(session, "root_id", "") or "")
    root = resolver.list(session, root_dir)
    out: list[NetdiskFile] = []
    stack = [(f, 0) for f in reversed(root)]
    seen_dirs: set[str] = set()
    if root_dir:
        seen_dirs.add(root_dir)
    while stack:
        em.control.check()
        file, depth = stack.pop()
        if not file.is_dir:
            out.append(file)
            if len(out) >= max_files:
                break
            continue
        if depth >= max_depth or not file.fid or file.fid in seen_dirs:
            continue
        seen_dirs.add(file.fid)
        children = resolver.list(session, file.fid)
        stack.extend((c, depth + 1) for c in reversed(children))
    return out


class GenericNetdiskEngine:
    """Reusable Engine base delegating share traversal & multi-chunk transfer to a NetdiskResolver."""

    key: str = ""
    label: str = ""
    chunks_cap: int = 4

    def make_resolver(self, http: NetdiskHttp):
        raise NotImplementedError

    def validate_url(self, url: str) -> str:
        return url

    def run(self, spec, em) -> None:
        from ..core.errors import IncompleteError, UnsupportedError
        from ..core.models import LinkKind
        from ..core.netdisk_preview import filter_selected_files
        from .base import caption_exists, is_dry_run, make_session, safe_name, user_dir, write_caption

        if spec.platform != self.key or spec.kind not in (LinkKind.SINGLE.value, LinkKind.COLLECTION.value):
            raise UnsupportedError(f"{self.label or self.key} 只支持分享下载链接")
        if spec.options.max_items == 0:
            em.log("本次没有选中要下载的文件")
            return
        url = self.validate_url(str(spec.url or "").strip())
        http = NetdiskHttp(make_session(spec), check=em.control.check, timeout=spec.options.timeout)
        resolver = self.make_resolver(http)
        share = resolver.open_session(url, pwd_from_query(url))
        em.control.check()
        files = collect_netdisk_files(resolver, share, em)
        if not files:
            em.log(f"这个 {self.label or self.key} 分享里没有可下载的文件")
            return
        files = filter_selected_files(files, spec)
        if not files:
            em.log("未匹配到选中的文件，跳过本次下载")
            return
        limit = spec.options.max_items
        if limit is not None and limit >= 0:
            files = files[:limit]

        folder = user_dir(spec, safe_name(share.title or f"{self.label or self.key}分享"))
        want_chunks = min(self.chunks_cap, max(1, int(getattr(spec.options, "chunks", 1) or 1)))
        downloader = make_netdisk_downloader(spec, em, session=http.session, chunks=want_chunks)
        targets = []
        for file in files:
            em.control.check()
            link = resolver.download_link(share, file)
            target = folder / safe_name(link.name or file.name or f"{self.key}_file")
            targets.append((target, file))
            downloader.add(
                link.url,
                target,
                headers=link.headers,
                size=link.size or None,
                refresh=link_refresher(resolver, share, file),
            )
        downloader.wait()
        if em.fail:
            raise IncompleteError("部分文件未保存成功")
        if spec.options.captions and not is_dry_run(spec):
            for target, file in targets:
                if target.is_file() and not caption_exists(folder / f"{target.stem}.txt"):
                    write_caption(
                        folder,
                        target.stem,
                        platform=self.key,
                        author=share.title or self.label or self.key,
                        date="",
                        url=url,
                        title=file.name,
                        text="",
                    )
