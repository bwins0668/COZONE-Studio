"""蓝奏云 / 蓝奏优享版分享下载（P2，匿名）。

One platform, two resolvers dispatched by host: the lanzou family's HTML share pages and
ilanzou's JSON API.  A share opens to a session, lists its files (a folder expands to its
entries, ilanzou subfolders recursively with a depth bound), and every file's direct link
carries the headers its CDN demands into the ordinary MediaDownloader.  No login, no upload,
no temporary copies -- both families download anonymously.  Protocol facts only from the
AGPL-3.0 reference; original implementation.
"""
from __future__ import annotations

from dataclasses import replace
from urllib.parse import urlsplit

from ..core.errors import IncompleteError, UnsupportedError
from ..core.models import LinkKind
from .base import Engine, MediaDownloader, caption_exists, is_dry_run, make_session, safe_name, user_dir, write_caption
from .netdisk import (
    NetdiskFile,
    NetdiskHttp,
    close_quietly,
    drain_downloader,
    link_refresher,
    netdisk_target_path,
    pwd_from_query,
)

KEY = "lanzou"
MAX_FOLDER_DEPTH = 12
MAX_FOLDER_FILES = 2000


class LanzouEngine(Engine):
    name = KEY

    def run(self, spec, em):
        from .ilanzou import ILanzouResolver, is_ilanzou_host
        from .lanzou import LANZOU_UA, LanzouResolver, is_lanzou_host

        if spec.platform != KEY or spec.kind not in (LinkKind.SINGLE.value, LinkKind.COLLECTION.value):
            raise UnsupportedError("蓝奏云只接受分享链接任务（单文件或文件夹）")
        if spec.options.max_items == 0:
            em.log("本次没有选中要下载的文件，未请求分享")
            return
        url = str(spec.url or "").strip()
        host = (urlsplit(url if "://" in url else "https://" + url).hostname or "").lower()
        if is_ilanzou_host(host):
            resolver_cls = ILanzouResolver
        elif is_lanzou_host(host):
            resolver_cls = LanzouResolver
        else:
            raise UnsupportedError("这不是蓝奏家族的分享链接")
        api_session = make_session(spec)
        resolver = None
        downloader = None
        try:
            resolver = resolver_cls(NetdiskHttp(api_session, check=em.control.check,
                                                timeout=spec.options.timeout, ua=LANZOU_UA))
            share = resolver.open_session(url, pwd_from_query(url))
            em.control.check()
            files = self._collect(resolver, share, em)
            if not files:
                em.log("这个分享里没有可下载的文件")
                return
            from ..core.netdisk_preview import filter_selected_files

            files = filter_selected_files(files, spec)
            if not files:
                em.log("未匹配到选中的文件，跳过本次下载")
                return
            limit = spec.options.max_items
            if limit is not None and limit >= 0:
                files = files[:limit]
            folder = user_dir(spec, safe_name(share.title or "蓝奏分享"))
            downloader = MediaDownloader(spec, em, session=resolver.http.session)
            targets = []
            cleanups: list[str] = []
            try:
                for file in files:
                    em.control.check()
                    link = resolver.download_link(share, file)
                    if link.cleanup:
                        cleanups.append(link.cleanup)
                    target = netdisk_target_path(
                        folder,
                        file,
                        link.name,
                        fallback="蓝奏文件",
                        create_parent=not is_dry_run(spec),
                    )
                    targets.append((target, file))
                    downloader.add(list(link.mirrors) or link.url, target, headers=link.headers, size=link.size or None,
                                   refresh=link_refresher(resolver, share, file, cleanups=cleanups))
                downloader.wait()
            finally:
                drain_downloader(downloader)
                if not is_dry_run(spec):
                    for tok in cleanups:
                        resolver.cleanup(tok)
            if em.fail:
                raise IncompleteError("部分文件未保存成功；不把分享当作已完整下载")
            if spec.options.captions and not is_dry_run(spec):
                for target, file in targets:
                    stem = target.stem
                    if target.is_file() and not caption_exists(target.parent / f"{stem}.txt"):
                        write_caption(target.parent, stem, platform=KEY, author=share.title or "蓝奏分享", date="",
                                      url=url, title=file.name, text="")
        finally:
            drain_downloader(downloader)
            close_quietly(resolver)
            close_quietly(api_session)

    def _collect(self, resolver, share, em) -> list[NetdiskFile]:
        """Root listing; ilanzou folders expand recursively (depth and count bounded)."""
        root_id = str(getattr(share, "root_id", "") or "")
        root = resolver.list(share, share.root_id)
        out: list[NetdiskFile] = []
        seen_dirs: set[str] = {root_id} if root_id else set()
        stack: list[tuple[NetdiskFile, int, str]] = [(file, 0, "") for file in reversed(root)]
        while stack:
            em.control.check()
            file, depth, cur_rel = stack.pop()
            if not file.is_dir:
                if cur_rel and not getattr(file, "rel_dir", ""):
                    file = replace(file, rel_dir=cur_rel)
                out.append(file)
                if len(out) >= MAX_FOLDER_FILES:
                    em.log(f"分享文件数超过 {MAX_FOLDER_FILES} 上限，仅下载前 {MAX_FOLDER_FILES} 个")
                    break
                continue
            if depth >= MAX_FOLDER_DEPTH:
                em.log(f"文件夹层级超过 {MAX_FOLDER_DEPTH} 层，更深的子文件夹未展开：{file.name}")
                continue
            dir_key = str(getattr(file, "fid", "") or "").strip()
            if not dir_key or dir_key in seen_dirs:
                continue
            seen_dirs.add(dir_key)
            sub_name = str(getattr(file, "name", "") or "").strip().strip("/\\")
            next_rel = f"{cur_rel}/{sub_name}" if (cur_rel and sub_name) else (sub_name or cur_rel)
            children = resolver.list(share, file.fid)
            stack.extend((child, depth + 1, next_rel) for child in reversed(children))
        return out