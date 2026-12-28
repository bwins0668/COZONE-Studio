"""夸克 / UC 网盘分享下载（P3a）：同一套 clouddrive 接口，两个注册平台。

游客可下小文件（直链绑定响应下发的 __pugs）；登录态免转存取链，夸克失败回退临时转存
（COZONE临时转存/tr_<唯一> → 下载 → 立即删，不污染用户网盘）。UC 视频走 video_preview
原画直链。凭据一律走既有凭据中心（make_session 加载用户 cookie），不新建存储。
协议事实来自静态逆向观察（AGPL 参考），原创实现。
"""
from __future__ import annotations

from dataclasses import replace

import requests

from ..core.errors import EngineError, IncompleteError, UnsupportedError
from ..core.models import LinkKind
from .base import (
    Engine, TooLarge, caption_exists, is_dry_run, make_session, report_planned,
    safe_name, user_dir, write_caption,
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
)
from .quark import QuarkFamilyResolver, share_id_of, quark as quark_config, uc as uc_config

MAX_FOLDER_DEPTH = 12
MAX_FOLDER_FILES = 2000


class _QuarkFamilyEngine(Engine):
    key = ""
    config_factory = staticmethod(quark_config)

    def run(self, spec, em):
        if spec.platform != self.key or spec.kind not in (LinkKind.SINGLE.value, LinkKind.COLLECTION.value):
            raise UnsupportedError(f"{self.key} 只接受分享链接任务（单文件或文件夹）")
        if spec.options.max_items == 0:
            em.log("本次没有选中要下载的文件，未请求分享")
            return
        config = self.config_factory()
        url = str(spec.url or "").strip()
        if not share_id_of(url):
            raise UnsupportedError("无法从链接中识别分享 ID（需要 /s/<id> 形态）")
        api_session = make_session(spec)
        http = NetdiskHttp(api_session, check=em.control.check,
                           timeout=spec.options.timeout, ua=config.api_ua)
        resolver = QuarkFamilyResolver(http, config)
        download_session = None
        downloader = None
        cleanups: list[str] = []
        targets = []
        try:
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
            folder = user_dir(spec, safe_name(share.title or f"{config.label}分享"))
            # link.headers carries the exact cookies the CDN demands (login string / guest __pugs);
            # a bare download session avoids duplicating them from a cookie jar.
            download_session = requests.Session()
            download_session.trust_env = False
            download_session.proxies = dict(http.session.proxies)
            downloader = make_netdisk_downloader(spec, em, session=download_session)
            for file in files:
                em.control.check()
                link = resolver.download_link(share, file)
                target = netdisk_target_path(
                    folder,
                    file,
                    link.name,
                    fallback="网盘文件",
                    create_parent=not is_dry_run(spec),
                )
                targets.append((target, file))
                if link.cleanup:
                    file_cleanups: list[str] = []
                    refresh = link_refresher(resolver, share, file, cleanups=file_cleanups)
                    self._fetch_with_cleanup(downloader, resolver, link, target, em, spec, refresh, file_cleanups)
                else:
                    refresh = link_refresher(resolver, share, file, cleanups=cleanups)
                    downloader.add(
                        list(link.mirrors) or link.url,
                        target,
                        headers=link.headers,
                        size=link.size or None,
                        refresh=refresh,
                    )
            downloader.wait()
        finally:
            drain_downloader(downloader)
            if not is_dry_run(spec):
                for tok in cleanups:
                    resolver.cleanup(tok)
            close_quietly(resolver)
            close_quietly(download_session)
            close_quietly(api_session)
        if em.fail:
            raise IncompleteError("部分文件未保存成功；不把分享当作已完整下载")
        if spec.options.captions and not is_dry_run(spec):
            for target, file in targets:
                if target.is_file() and not caption_exists(target.parent / f"{target.stem}.txt"):
                    write_caption(target.parent, target.stem, platform=self.key, author=share.title or config.label,
                                  date="", url=url, title=file.name, text="")

    def _fetch_with_cleanup(self, downloader, resolver, link, target, em, spec, refresh=None, extra_cleanups=None):
        """A temporary-copy link: download serially, delete the copy (and any refresh copies) even on failure."""
        em.add_total(1)
        try:
            if is_dry_run(spec):
                report_planned(em, target)
                return
            downloader.fetch(link.url, target, headers=link.headers, size=link.size or None, refresh=refresh)
            em.file("ok", str(target))
        except TooLarge as error:
            em.file("skip", str(target), str(error))
        except EngineError as error:
            em.file("fail", str(target), str(error))
            raise
        finally:
            if not is_dry_run(spec):
                resolver.cleanup(link.cleanup)
                for tok in (extra_cleanups or ()):
                    resolver.cleanup(tok)

    def _collect(self, resolver, share, em) -> list[NetdiskFile]:
        root_id = str(share.root_id or "0")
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


class QuarkEngine(_QuarkFamilyEngine):
    name = "quark"
    key = "quark"
    config_factory = staticmethod(quark_config)


class UcEngine(_QuarkFamilyEngine):
    name = "uc"
    key = "uc"
    config_factory = staticmethod(uc_config)