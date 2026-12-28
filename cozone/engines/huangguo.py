"""huangguoai.com 短剧分享解析（P8 站点解析器）。

页面 SSR 无直链，媒体由运行时 playback API 发放：POST /api/videos/{id}/episodes/{ep}/playback
（公开、无需登录）返回 streams.main 的 AES-128 HLS 清单（auth_key 签名 CDN）。取清单后交既有
media_streams（P1 AES-128 本地解密）下载。只取协议事实，原创实现；不绕授权/DRM。
"""
from __future__ import annotations

import re
from urllib.parse import urlsplit

import requests

from ..core.errors import PermanentError, TransientError
from ..core.media_discovery import make_candidate
from . import media_streams
from .base import safe_name

_HOSTS = {"huangguoai.com", "www.huangguoai.com"}
_PATH = re.compile(r"^/video/(?P<id>\d+)(?:/ep-(?P<ep>\d+))?/?$")
_API = "https://huangguoai.com/api/videos/{id}/episodes/{ep}/playback"


def close_quietly(obj) -> None:
    fn = getattr(obj, "close", None)
    if callable(fn):
        try:
            fn()
        except Exception:  # noqa: BLE001
            pass


def match(url: str):
    parsed = urlsplit(str(url or ""))
    if (parsed.hostname or "").lower() not in _HOSTS:
        return None
    return _PATH.match(parsed.path)


def resolve_playlist(url: str, *, session=None, check=None, proxy: str | None = None) -> tuple[str, str]:
    """(ep_title, m3u8_url) for the episode addressed by ``url`` (default ep 1)."""
    m = match(url)
    if m is None:
        raise PermanentError("不是 huangguoai 视频页")
    vid, ep = m.group("id"), m.group("ep") or "1"
    owns_session = session is None
    if owns_session:
        sess = requests.Session()
        sess.trust_env = False
        if proxy:
            sess.proxies = {"http": proxy, "https": proxy}
    else:
        sess = session
    try:
        if check:
            check()
        try:
            resp = sess.post(_API.format(id=vid, ep=ep), json={}, timeout=25,
                             headers={"User-Agent": "Mozilla/5.0", "Referer": str(url)})
        except requests.RequestException as exc:
            raise TransientError(f"huangguoai 播放接口请求失败：{type(exc).__name__}") from None
        try:
            if resp.status_code != 200:
                raise TransientError(f"huangguoai 播放接口返回 HTTP {resp.status_code}")
            try:
                data = resp.json()["data"]
                main = data["streams"]["main"]
                title = data.get("title") or f"第{ep}集"
            except (ValueError, KeyError, TypeError):
                raise PermanentError("huangguoai 播放接口未返回可用清单（可能需登录或已下架）") from None
        finally:
            close_quietly(resp)
        if not main:
            raise PermanentError("huangguoai 该集暂无公开播放源")
        return title, main
    finally:
        if owns_session:
            close_quietly(sess)


def run(spec, em) -> None:
    from .base import user_dir

    title, main = resolve_playlist(spec.url, check=em.control.check, proxy=spec.proxy)
    candidate = make_candidate(main, kind="hls", evidence=("huangguoai-playback",))
    if candidate is None:
        raise PermanentError("无法构造 huangguoai 流媒体候选")
    folder = user_dir(spec, safe_name("huangguoai"))
    target = folder / (safe_name(title) + ".mp4")
    em.add_total(1)
    em.control.check()
    result = media_streams.download_stream(candidate, target, referer=spec.url, proxy=spec.proxy,
                                           cancel=lambda: em.control.stopped, ffmpeg=spec.ffmpeg,
                                           on_progress=lambda done, total: em.bytes(target.name, done, total))
    em.file("ok", str(result.path), f"HLS {result.segments} 分片")
