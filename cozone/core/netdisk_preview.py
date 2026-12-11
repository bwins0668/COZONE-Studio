"""Login-free share folder preview & selective file filtering for all 7 netdisks."""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Iterable
from urllib.parse import urlsplit

import requests

from ..engines.netdisk import NetdiskFile, NetdiskHttp, pwd_from_query
from . import router

MAX_PREVIEW_DEPTH = 6
MAX_PREVIEW_FILES = 500


@dataclass(frozen=True)
class SharePreview:
    platform: str
    title: str
    url: str
    files: tuple[NetdiskFile, ...]
    total_bytes: int


def filter_selected_files(files: Iterable[NetdiskFile], spec) -> list[NetdiskFile]:
    """Filter collected netdisk files by spec.options.media['selected_fids'] when present."""
    items = list(files)
    media = getattr(getattr(spec, "options", None), "media", None)
    if not isinstance(media, dict):
        return items
    raw_fids = media.get("selected_fids")
    if not isinstance(raw_fids, (list, tuple)) or not raw_fids:
        return items
    wanted = {str(x) for x in raw_fids if str(x)}
    if not wanted:
        return items
    filtered = [f for f in items if str(f.fid) in wanted or str(f.token) in wanted]
    return filtered


def _make_resolver(platform: str, url: str, http: NetdiskHttp):
    if platform == "baidu":
        from ..engines.baidu import BaiduResolver
        return BaiduResolver(http)
    if platform == "ctfile":
        from ..engines.ctfile import CtFileResolver
        return CtFileResolver(http)
    if platform == "lanzou":
        from ..engines.ilanzou import is_ilanzou_host

        host = (urlsplit(url).hostname or "").lower()
        if is_ilanzou_host(host):
            from ..engines.ilanzou import ILanzouResolver
            return ILanzouResolver(http)
        from ..engines.lanzou import LanzouResolver
        return LanzouResolver(http)
    if platform in ("quark", "uc"):
        from ..engines.quark import QuarkFamilyResolver, quark as quark_config, uc as uc_config
        return QuarkFamilyResolver(http, uc_config() if platform == "uc" else quark_config())
    if platform == "pan123":
        from ..engines.pan123 import Pan123Resolver
        return Pan123Resolver(http)
    if platform == "aliyun":
        from ..engines.aliyun import AliyunResolver
        return AliyunResolver(http)
    if platform == "xunlei":
        from ..engines.xunlei import XunleiResolver
        return XunleiResolver(http)
    if platform == "cloud189":
        from ..engines.cloud189 import Cloud189Resolver
        return Cloud189Resolver(http)
    if platform == "cloud139":
        from ..engines.cloud139 import Cloud139Resolver
        return Cloud139Resolver(http)
    if platform == "pikpak":
        from ..engines.pikpak import PikPakResolver
        return PikPakResolver(http)
    if platform == "gofile":
        from ..engines.gofile import GofileResolver
        return GofileResolver(http)
    if platform == "pixeldrain":
        from ..engines.pixeldrain import PixeldrainResolver
        return PixeldrainResolver(http)
    if platform == "mediafire":
        from ..engines.mediafire import MediaFireResolver
        return MediaFireResolver(http)
    if platform == "gdrive":
        from ..engines.gdrive import GDriveResolver
        return GDriveResolver(http)
    raise ValueError(f"平台 {platform} 暂不支持分享目录预览")


def apply_cookie_spec(sess: requests.Session, cookie_spec) -> bool:
    """Load cookies from a cookie_spec dict (or TaskSpec) into *sess* preserving domain/path."""
    if not cookie_spec:
        return False
    try:
        from ..engines.base import load_cookiejar

        jar = load_cookiejar(cookie_spec)
        if jar is None:
            return False
        added = False
        for ck in jar:
            sess.cookies.set_cookie(ck)
            added = True
        return added
    except Exception:  # noqa: BLE001
        return False


def list_share_files(
    url: str,
    pwd: str = "",
    *,
    proxy: str | None = None,
    cookie_spec=None,
    timeout: float = 15.0,
    stop=None,
    resolver_factory=None,
) -> SharePreview:
    """List files inside a public netdisk share (using optional cookies when provided)."""
    clean_url = router.unwrap_share_url(str(url or "").strip())
    route = router.safe_classify(clean_url)
    plat = route.platform.value
    if plat not in (
        "baidu", "ctfile", "lanzou", "quark", "uc", "pan123", "aliyun", "xunlei",
        "cloud189", "cloud139", "pikpak", "gofile", "pixeldrain", "mediafire", "gdrive",
    ):
        raise ValueError("仅支持受支持网盘分享链接的目录预览与选文件下载")

    sess = requests.Session()
    sess.trust_env = False
    if proxy:
        sess.proxies = {"http": proxy, "https": proxy}
    if cookie_spec:
        apply_cookie_spec(sess, cookie_spec)

    def _check():
        if stop is not None and (stop() if callable(stop) else stop.is_set()):
            raise RuntimeError("已取消预览")

    http = NetdiskHttp(sess, check=_check, timeout=timeout)
    resolver = resolver_factory(plat, clean_url, http) if callable(resolver_factory) else _make_resolver(plat, clean_url, http)
    code = str(pwd or "").strip() or pwd_from_query(clean_url)
    try:
        share = resolver.open_session(clean_url, code)
        raw_root = str(getattr(share, "root_id", "") or "").strip()
        root_dir = "" if raw_root in ("", "/") else raw_root
        root = resolver.list(share, root_dir)
        out: list[NetdiskFile] = []
        seen_dirs: set[str] = set()
        if root_dir:
            seen_dirs.add(root_dir)
        stack: list[tuple[NetdiskFile, int, str]] = [(f, 0, "") for f in reversed(root)]
        while stack:
            _check()
            item, depth, cur_rel = stack.pop()
            if not item.is_dir:
                existing_rel = str(getattr(item, "rel_dir", "") or "").strip().strip("/\\")
                if cur_rel and not existing_rel:
                    item = replace(item, rel_dir=cur_rel)
                elif cur_rel and existing_rel and not existing_rel.startswith(cur_rel + "/"):
                    item = replace(item, rel_dir=f"{cur_rel}/{existing_rel}")
                out.append(item)
                if len(out) >= MAX_PREVIEW_FILES:
                    break
                continue
            if depth >= MAX_PREVIEW_DEPTH:
                continue
            dir_key = str(getattr(item, "fid", "") or "").strip()
            if not dir_key or dir_key in seen_dirs:
                continue
            seen_dirs.add(dir_key)
            sub_name = str(getattr(item, "name", "") or "").strip().strip("/\\")
            next_rel = f"{cur_rel}/{sub_name}" if (cur_rel and sub_name) else (sub_name or cur_rel)
            children = resolver.list(share, item.fid)
            stack.extend((c, depth + 1, next_rel) for c in reversed(children))
        total_b = sum(max(0, int(f.size or 0)) for f in out)
        return SharePreview(
            platform=plat,
            title=str(getattr(share, "title", "") or clean_url),
            url=clean_url,
            files=tuple(out),
            total_bytes=total_b,
        )
    finally:
        close_fn = getattr(resolver, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception:
                pass
        sess.close()
