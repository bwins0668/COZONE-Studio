"""快手（kuaishou.com / v.kuaishou.com）公开短视频与图集无水印提取引擎。"""
from __future__ import annotations

import html as _html
import json
import re

from ..core.errors import NeedVerifyError, PermanentError
from .web_content import ContentEngineBase, ContentMediaItem, ContentPageResult


class KuaishouEngine(ContentEngineBase):
    name = "kuaishou"
    key = "kuaishou"
    label = "快手"

    def extract(self, session, spec, em) -> ContentPageResult:
        _status, body, final_url = self.fetch_html(session, spec, em, spec.url)
        low = body.lower()
        if any(tok in low for tok in ("captcha", "geetest", "滑动验证", "安全验证")) and "photourl" not in low:
            raise NeedVerifyError("快手页面触发安全验证，请在「嗅探/工坊」打开页面完成后下载")
        if any(tok in body for tok in ("作品不存在", "已删除", "找不到该作品")):
            raise PermanentError("快手作品不存在或已被作者删除")

        title = ""
        author = ""
        caption_txt = ""
        items: list[ContentMediaItem] = []

        # Parse embedded window.__APOLLO_STATE__ or INIT_STATE JSON first
        m_apollo = re.search(r"window\.__(?:APOLLO|INIT)_STATE__\s*=\s*(\{.*?\})\s*;?\s*</script>", body, re.S)
        if m_apollo:
            raw_json = m_apollo.group(1).replace(":undefined", ":null")
            try:
                blob = json.loads(raw_json)
            except Exception:
                blob = {}
            self._walk_apollo(blob, items, meta := {})
            title = meta.get("title", "")
            author = meta.get("author", "")
            caption_txt = meta.get("caption", "")

        if not items:
            # Regex fallback for photoUrl / MP4 / og:image
            for m_vid in re.finditer(r'"photoUrl"\s*:\s*"(https?:\\?/\\?/[^"]+)"', body):
                u = m_vid.group(1).replace("\\u002F", "/").replace("\\/", "/")
                if u not in [x.url for x in items]:
                    items.append(ContentMediaItem(url=u, media_type="video", headers={"User-Agent": self.default_ua, "Referer": final_url}))
            if not items:
                m_tag = re.search(r'<video[^>]+src=["\'](https?://[^"\']+)["\']', body, re.I)
                if m_tag:
                    items.append(ContentMediaItem(url=_html.unescape(m_tag.group(1)), media_type="video", headers={"User-Agent": self.default_ua, "Referer": final_url}))

        if not title:
            m_t = re.search(r"<title>([^<]+)</title>", body, re.I)
            title = _html.unescape(m_t.group(1)).split(" - 快手", 1)[0].strip() if m_t else "快手作品"

        return ContentPageResult(title=title, author=author or title, text=caption_txt, items=items)

    def _walk_apollo(self, obj, items: list[ContentMediaItem], meta: dict) -> None:
        if isinstance(obj, dict):
            if isinstance(obj.get("caption"), str) and not meta.get("caption"):
                meta["caption"] = obj["caption"].strip()
                meta.setdefault("title", obj["caption"].splitlines()[0][:60].strip())
            if isinstance(obj.get("userName"), str) and not meta.get("author"):
                meta["author"] = obj["userName"].strip()
            purl = obj.get("photoUrl") or obj.get("playUrl")
            if isinstance(purl, str) and purl.startswith("http"):
                if purl not in [x.url for x in items]:
                    items.append(ContentMediaItem(url=purl, media_type="video", headers={"User-Agent": self.default_ua, "Referer": "https://www.kuaishou.com/"}))
            # Image atlas list
            atlas = obj.get("atlas")
            if isinstance(atlas, dict):
                cdn_list = atlas.get("cdn") or ("https://tx2.a.kwimgs.com",)
                prefix = str(cdn_list[0] if cdn_list else "https://tx2.a.kwimgs.com")
                if not prefix.startswith("http"):
                    prefix = "https://" + prefix.lstrip("/")
                for rel in atlas.get("list") or ():
                    if isinstance(rel, str):
                        img_url = rel if rel.startswith("http") else f"{prefix.rstrip('/')}/{rel.lstrip('/')}"
                        if img_url not in [x.url for x in items]:
                            items.append(ContentMediaItem(url=img_url, media_type="image", headers={"User-Agent": self.default_ua, "Referer": "https://www.kuaishou.com/"}))
            for v in obj.values():
                self._walk_apollo(v, items, meta)
        elif isinstance(obj, list):
            for it in obj:
                self._walk_apollo(it, items, meta)
