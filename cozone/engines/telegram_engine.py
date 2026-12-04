"""Telegram 公开频道帖（t.me/s/channel/post）直采图片、视频与文案引擎。"""
from __future__ import annotations

import html as _html
import re

from ..core.errors import PermanentError
from .web_content import ContentEngineBase, ContentMediaItem, ContentPageResult

_PHOTO_RE = re.compile(r"""tgme_widget_message_photo_wrap[^>]+style=["'][^"']*url\(['"]?(https?://[^'")]+)['"]?\)""", re.I)
_VIDEO_RE = re.compile(r"""<video[^>]+src=["'](https?://[^"']+)["']""", re.I)
_TEXT_RE = re.compile(r"""<div[^>]+class=["'][^"']*tgme_widget_message_text[^"']*["'][^>]*>(.*?)</div>""", re.I | re.S)


class TelegramEngine(ContentEngineBase):
    name = "telegram"
    key = "telegram"
    label = "Telegram"

    def extract(self, session, spec, em) -> ContentPageResult:
        _status, body, final_url = self.fetch_html(session, spec, em, spec.url)
        if "tgme_page_post" not in body and "tgme_widget_message" not in body and "If you have <strong>Telegram</strong>" in body:
            raise PermanentError("该 Telegram 频道未开启公开网页预览 (/s/) 或帖子不存在")

        m_ch = re.search(r'class=["\']tgme_channel_info_header_title["\'][^>]*>(.*?)</div>', body, re.S)
        author = _html.unescape(re.sub(r"<[^>]+>", "", m_ch.group(1))).strip() if m_ch else "Telegram"
        m_title = re.search(r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)["\']', body)
        title = _html.unescape(m_title.group(1)).strip() if m_title else author

        items: list[ContentMediaItem] = []
        seen: set[str] = set()
        for raw in _PHOTO_RE.findall(body):
            u = _html.unescape(raw).strip()
            if u not in seen:
                seen.add(u)
                items.append(ContentMediaItem(url=u, media_type="image", headers={"User-Agent": self.default_ua, "Referer": final_url}))
        for raw in _VIDEO_RE.findall(body):
            u = _html.unescape(raw).strip()
            if u not in seen:
                seen.add(u)
                items.append(ContentMediaItem(url=u, media_type="video", headers={"User-Agent": self.default_ua, "Referer": final_url}))

        texts = [re.sub(r"\s+", " ", _html.unescape(re.sub(r"<[^>]+>", " ", m))).strip() for m in _TEXT_RE.findall(body)]
        prose = "\n\n".join(t for t in texts if t)
        return ContentPageResult(title=title, author=author, text=prose, items=items)
