"""迅雷云盘分享下载引擎（支持分享目录列表、预览选文件与直链多线程下载）。"""
from __future__ import annotations

from ..core.errors import IncompleteError, UnsupportedError
from ..core.models import LinkKind
from .base import (
    Engine,
    caption_exists,
    is_dry_run,
    make_session,
    safe_name,
    user_dir,
    write_caption,
)
from .netdisk import NetdiskFile, NetdiskHttp, link_refresher, make_netdisk_downloader, pwd_from_query

MAX_FOLDER_DEPTH = 12
MAX_FOLDER_FILES = 2000


class XunleiEngine(Engine):
    name = "xunlei"
    key = "xunlei"

    def run(self, spec, em):
        from .xunlei import XunleiResolver, share_id_of

        if spec.platform != self.key or spec.kind not in (LinkKind.SINGLE.value, LinkKind.COLLECTION.value):
            raise UnsupportedError("迅雷云盘只接受 /s/<id> 分享链接任务")
        if spec.options.max_items == 0:
            em.log("本次没有选中要下载的文件")
            return
        url = str(spec.url or "").strip()
        if not share_id_of(url):
            raise UnsupportedError("无法从链接中识别迅雷云盘 share_id")
        http = NetdiskHttp(make_session(spec), check=em.control.check, timeout=spec.options.timeout)
        resolver = XunleiResolver(http)
        share = resolver.open_session(url, pwd_from_query(url))
        em.control.check()
        files = self._collect(resolver, share, em)
        if not files:
            em.log("这个迅雷分享里没有可下载的文件")
            return
        from ..core.netdisk_preview import filter_selected_files

        files = filter_selected_files(files, spec)
        if not files:
            em.log("未匹配到选中的文件，跳过本次下载")
            return
        limit = spec.options.max_items
        if limit is not None and limit >= 0:
            files = files[:limit]

        folder = user_dir(spec, safe_name(share.title or "迅雷云盘分享"))
        want_chunks = min(4, max(1, int(getattr(spec.options, "chunks", 1) or 1)))
        downloader = make_netdisk_downloader(spec, em, session=http.session, chunks=want_chunks)
        targets = []
        for file in files:
            em.control.check()
            link = resolver.download_link(share, file)
            target = folder / safe_name(link.name or file.name or "迅雷文件")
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
                        author=share.title or "迅雷云盘",
                        date="",
                        url=url,
                        title=file.name,
                        text="",
                    )

    def _collect(self, resolver, share, em) -> list[NetdiskFile]:
        root = resolver.list(share, "")
        out: list[NetdiskFile] = []
        stack = [(f, 0) for f in reversed(root)]
        while stack:
            em.control.check()
            file, depth = stack.pop()
            if not file.is_dir:
                out.append(file)
                if len(out) >= MAX_FOLDER_FILES:
                    em.log(f"分享文件数超过 {MAX_FOLDER_FILES} 上限，仅下载前 {MAX_FOLDER_FILES} 个")
                    break
                continue
            if depth >= MAX_FOLDER_DEPTH:
                em.log(f"文件夹层级超过 {MAX_FOLDER_DEPTH} 层，更深的子文件夹未展开：{file.name}")
                continue
            children = resolver.list(share, file.fid)
            stack.extend((c, depth + 1) for c in reversed(children))
        return out
