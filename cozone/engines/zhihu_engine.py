"""知乎（zhihu.com / zhuanlan.zhihu.com）专栏、问答与视频高清提取引擎。"""
from __future__ import annotations

import html as _html
import json
import re

from ..core.errors import NeedVerifyError, PermanentError
from .web_content import ContentEngineBase, ContentMediaItem, ContentPageResult

_IMG_ORIG_RE = re.compile(r"""(?:data-original|data-actualsrc|src)=["'](https?://pic\d?\.zhimg\.com/[^"'\s]+)["']""", re.I)
_TAG_STRIP_RE = re.compile(r"<[^>]+>")


class ZhihuEngine(ContentEngineBase):
    name = "zhihu"
    key = "zhihu"
    label = "知乎"

    def extract(self, session, spec, em) -> ContentPageResult:
        _status, body, final_url = self.fetch_html(session, spec, em, spec.url)
        if any(tok in body for tok in ("安全验证", "请完成验证", "__zse_ck")) and "js-initialData" not in body:
            raise NeedVerifyError("知乎触发反爬验证，请在「嗅探/工坊」或账号中心配置知乎 Cookie 后下载")
        if "<title>404" in body or "你似乎来到了没有知识存在的荒原" in body:
            raise PermanentError("知乎内容不存在或已被删除")

        title = ""
        author = ""
        prose = ""
        items: list[ContentMediaItem] = []
        seen_urls: set[str] = set()

        m_init = re.search(r'<script[^>]+id=["\']js-initialData["\'][^>]*>(.*?)</script>', body, re.S | re.I)
        if m_init:
            try:
                data = json.loads(_html.unescape(m_init.group(1)))
            except Exception:
                data = {}
            entities = ((data.get("initialState") or {}).get("entities")) or {}
            for col_name in ("articles", "answers", "zvideos", "pins"):
                for obj in (entities.get(col_name) or {}).values():
                    if not isinstance(obj, dict):
                        continue
                    title = title or str(obj.get("title") or ((obj.get("question") or {}).get("title")) or "").strip()
                    aobj = obj.get("author") or {}
                    if isinstance(aobj, dict):
                        author = author or str(aobj.get("name") or "").strip()
                    content_html = str(obj.get("content") or obj.get("description") or "")
                    if content_html:
                        prose = prose or re.sub(r"\s+", " ", _html.unescape(_TAG_STRIP_RE.sub(" ", content_html))).strip()
                        for img_u in _IMG_ORIG_RE.findall(content_html):
                            if img_u not in seen_urls and "_r." in img_u or img_u.endswith((".jpg", ".png", ".webp", ".gif")):
                                seen_urls.add(img_u)
                                items.append(ContentMediaItem(url=img_u, media_type="image", headers={"User-Agent": self.default_ua, "Referer": final_url}))
                    # ZVideo playlist
                    video_obj = obj.get("video") or {}
                    if isinstance(video_obj, dict):
                        pl = video_obj.get("playlist") or {}
                        for qk in ("hd", "sd", "ld"):
                            play_u = str(((pl.get(qk) or {}).get("playUrl")) or "").strip()
                            if play_u and play_u not in seen_urls:
                                seen_urls.add(play_u)
                                items.append(ContentMediaItem(url=play_u, media_type="video", headers={"User-Agent": self.default_ua, "Referer": final_url}))
                                break

        for img_u in _IMG_ORIG_RE.findall(body):
            if img_u not in seen_urls and ("_r." in img_u or "/v2-" in img_u):
                seen_urls.add(img_u)
                items.append(ContentMediaItem(url=img_u, media_type="image", headers={"User-Agent": self.default_ua, "Referer": final_url}))

        if not title:
            m_t = re.search(r"<title>([^<]+)</title>", body, re.I)
            title = _html.unescape(m_t.group(1)).split(" - 知乎", 1)[0].strip() if m_t else "知乎内容"

        return ContentPageResult(title=title, author=author or title, text=prose, items=items)
