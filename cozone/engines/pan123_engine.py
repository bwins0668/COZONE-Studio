"""123 云盘分享下载（P3c）：匿名列目录，登录（Bearer authorToken）取链。

凭据走既有凭据中心 login_meta（authorToken）；resolver 内部完成 CRC32 签名与
base64/auto_redirect 解包。下载直链自带授权，下载头仅 Dart UA + Referer。
协议事实来自静态逆向观察（AGPL 参考），原创实现。
"""
from __future__ import annotations

from dataclasses import replace

import requests

from ..core.cookies import read_login_meta
from ..core.errors import IncompleteError, UnsupportedError
from ..core.models import LinkKind
from .base import (
    Engine, caption_exists, is_dry_run, make_session, safe_name, user_dir, write_caption,
)
from .netdisk import (
    NetdiskFile,
    NetdiskHttp,
    close_quietly,
    drain_downloader,
    link_refresher,
    make_netdisk_downloader,
    netdisk_target_path,
    pwd_from_query,
    token_login_opted_out,
)

MAX_FOLDER_DEPTH = 12
MAX_FOLDER_FILES = 2000


class Pan123Engine(Engine):
    name = "pan123"
    key = "pan123"

    def run(self, spec, em):
        from .pan123 import Pan123Resolver, share_id_of

        if spec.platform != self.key or spec.kind not in (LinkKind.SINGLE.value, LinkKind.COLLECTION.value):
            raise UnsupportedError("123 云盘只接受分享链接任务（单文件或文件夹）")
        if spec.options.max_items == 0:
            em.log("本次没有选中要下载的文件，未请求分享")
            return
        url = str(spec.url or "").strip()
        if not share_id_of(url):
            raise UnsupportedError("无法从链接中识别分享 ID（需要 /s/<key> 形态）")
        if token_login_opted_out(spec, self.key):
            token = ""
        else:
            meta = read_login_meta(self.key) or {}
            token = str(meta.get("authorToken") or "")
        api_session = make_session(spec)
        http = NetdiskHttp(api_session, check=em.control.check, timeout=spec.options.timeout)
        resolver = None
        download_session = None
        downloader = None
        try:
            resolver = Pan123Resolver(http, token=token)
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
            folder = user_dir(spec, safe_name(share.title or "123云盘分享"))
            download_session = requests.Session()
            download_session.trust_env = False
            download_session.proxies = dict(http.session.proxies)
            want_chunks = min(4, max(1, int(getattr(spec.options, "chunks", 4) or 4)))
            downloader = make_netdisk_downloader(spec, em, session=download_session, chunks=want_chunks)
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
                        fallback="网盘文件",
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
                close_quietly(download_session)
            if em.fail:
                raise IncompleteError("部分文件未保存成功；不把分享当作已完整下载")
            if spec.options.captions and not is_dry_run(spec):
                for target, file in targets:
                    if target.is_file() and not caption_exists(target.parent / f"{target.stem}.txt"):
                        write_caption(target.parent, target.stem, platform=self.key, author=share.title or "123云盘",
                                      date="", url=url, title=file.name, text="")
        finally:
            drain_downloader(downloader)
            close_quietly(download_session)
            close_quietly(resolver)
            close_quietly(api_session)

    def _collect(self, resolver, share, em) -> list[NetdiskFile]:
        root_id = str(share.root_id or "")
        root = resolver.list(share, root_id)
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