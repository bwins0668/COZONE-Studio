"""Shared base for lightweight HTML/JSON content platform engines (P7: Kuaishou, Zhihu, WeChat, Telegram, GitHub)."""
from __future__ import annotations

from dataclasses import dataclass, field
import os
import re
from typing import Optional
from urllib.parse import unquote, urlsplit

from ..core.errors import IncompleteError, NetworkDownError, PermanentError, RateLimitedError, TransientError, UnsupportedError, is_network_down
from .base import Engine, MediaDownloader, caption_exists, is_dry_run, make_session, safe_name, user_dir, write_caption

WEB_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
)


@dataclass(frozen=True)
class ContentMediaItem:
    url: str
    filename: str = ""
    media_type: str = "image"  # "image" | "video" | "audio" | "file"
    headers: dict[str, str] = field(default_factory=dict)


@dataclass
class ContentPageResult:
    title: str
    author: str = ""
    date: str = ""
    text: str = ""
    items: list[ContentMediaItem] = field(default_factory=list)
    extra: dict[str, str] = field(default_factory=dict)


def infer_filename(url: str, idx: int, default_ext: str) -> str:
    path = urlsplit(str(url or "")).path
    base = safe_name(os.path.basename(unquote(path)) or f"media_{idx:03d}.{default_ext.lstrip('.')}")
    if "." not in base:
        base = f"{base}.{default_ext.lstrip('.')}"
    return base


class ContentEngineBase(Engine):
    """Unified HTML/API extraction -> media filtering -> MediaDownloader -> .txt caption base class."""

    key: str = ""
    label: str = ""
    default_ua: str = WEB_UA

    def extract(self, session, spec, em) -> ContentPageResult:
        raise NotImplementedError

    def _get(self, session, url: str, em, *, headers: Optional[dict[str, str]] = None, max_bytes: int = 8 * 1024 * 1024) -> tuple[int, dict, bytes, str]:
        em.control.check()
        hdrs = {"User-Agent": self.default_ua}
        if headers:
            hdrs.update(headers)
        try:
            res = session.get(url, headers=hdrs, timeout=spec_timeout(headers), allow_redirects=True, stream=True)
        except Exception as exc:
            if is_network_down(exc):
                raise NetworkDownError(f"网络不可用：{exc}") from exc
            raise TransientError(f"{self.label or self.key} 请求失败：{exc}") from exc
        with res:
            if res.status_code == 429:
                raise RateLimitedError(f"{self.label or self.key} 请求过于频繁，请稍后重试")
            if res.status_code == 404:
                raise PermanentError(f"{self.label or self.key} 内容不存在或已被删除")
            buf = bytearray()
            for ch in res.iter_content(64 * 1024):
                em.control.check()
                buf.extend(ch)
                if len(buf) > max_bytes:
                    break
            return res.status_code, dict(res.headers), bytes(buf), res.url

    def fetch_html(self, session, spec, em, url: str, *, headers: Optional[dict[str, str]] = None) -> tuple[int, str, str]:
        em.control.check()
        hdrs = {"User-Agent": self.default_ua, "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"}
        if headers:
            hdrs.update(headers)
        try:
            res = session.get(url, headers=hdrs, timeout=spec.options.timeout, allow_redirects=True, stream=True)
        except Exception as exc:
            if is_network_down(exc):
                raise NetworkDownError(f"网络不可用：{exc}") from exc
            raise TransientError(f"{self.label or self.key} 请求失败：{exc}") from exc
        with res:
            if res.status_code == 429:
                raise RateLimitedError(f"{self.label or self.key} 请求过于频繁，请稍后重试")
            if res.status_code == 404:
                raise PermanentError(f"{self.label or self.key} 页面不存在或已被删除")
            buf = bytearray()
            for ch in res.iter_content(64 * 1024):
                em.control.check()
                buf.extend(ch)
                if len(buf) > 4 * 1024 * 1024:
                    break
            enc = res.encoding if (res.encoding and res.encoding.lower() != "iso-8859-1") else ""
            raw = bytes(buf)
            if not enc:
                m_cs = re.search(rb'<meta[^>]+charset=["\']?([A-Za-z0-9_-]+)', raw[:2048], re.I)
                enc = m_cs.group(1).decode("ascii", "ignore") if m_cs else "utf-8"
            return res.status_code, raw.decode(enc or "utf-8", errors="replace"), res.url

    def _want_item(self, item: ContentMediaItem, spec) -> bool:
        mt = item.media_type
        if mt == "video":
            return bool(getattr(spec.options, "videos", True))
        if mt == "image":
            return bool(getattr(spec.options, "images", True))
        if mt == "audio":
            return bool(getattr(spec.options, "audios", True))
        if mt == "file":
            return bool(getattr(spec.options, "documents", True)) or bool(getattr(spec.options, "videos", True))
        return True

    def run(self, spec, em) -> None:
        if spec.platform != self.key:
            raise UnsupportedError(f"{self.label or self.key} 不支持当前链接类型")
        if spec.options.max_items == 0:
            em.log("本次跳过（max_items=0）")
            return
        sess = make_session(spec)
        downloader: Optional[MediaDownloader] = None
        try:
            page = self.extract(sess, spec, em)
            selected = [it for it in page.items if it.url and self._want_item(it, spec)]
            limit = spec.options.max_items
            if limit is not None and limit >= 0:
                selected = selected[:limit]

            folder = user_dir(spec, safe_name(page.author or page.title or self.label or self.key))
            if not selected:
                if spec.options.captions and (page.text or page.title) and not is_dry_run(spec):
                    stem = safe_name(page.title or f"{self.key}_note")
                    if not caption_exists(folder / f"{stem}.txt"):
                        write_caption(
                            folder, stem, platform=self.key, author=page.author, date=page.date,
                            url=spec.url, title=page.title, text=page.text, extra=page.extra or None,
                        )
                    em.log(f"未检测到媒体附件，已保存{self.label or self.key}正文到文案文件")
                    return
                em.log(f"{self.label or self.key} 页面中没有符合过滤条件的可下载媒体")
                return

            downloader = MediaDownloader(spec, em, session=sess)
            used_names: set[str] = set()
            targets: list[tuple[object, ContentMediaItem]] = []
            for idx, it in enumerate(selected, 1):
                em.control.check()
                ext = {"video": "mp4", "audio": "mp3", "file": "bin"}.get(it.media_type, "jpg")
                fname = safe_name(it.filename or infer_filename(it.url, idx, ext))
                if fname in used_names:
                    stem, suf = os.path.splitext(fname)
                    fname = f"{stem}_{idx}{suf}"
                used_names.add(fname)
                target = folder / fname
                targets.append((target, it))
                downloader.add(it.url, target, headers=it.headers or {"User-Agent": self.default_ua, "Referer": spec.url})
            downloader.wait()
            if em.fail:
                raise IncompleteError("部分媒体保存失败")
            if spec.options.captions and (page.text or page.title) and not is_dry_run(spec):
                stem = targets[0][0].stem if targets else safe_name(page.title or self.key)
                if not caption_exists(folder / f"{stem}.txt"):
                    write_caption(
                        folder, stem, platform=self.key, author=page.author, date=page.date,
                        url=spec.url, title=page.title, text=page.text, extra=page.extra or None,
                    )
        finally:
            if downloader is not None:
                downloader.close()
            close_sess = getattr(sess, "close", None)
            if callable(close_sess):
                try:
                    close_sess()
                except Exception:  # noqa: BLE001
                    pass


def spec_timeout(headers) -> float:
    return 25.0
