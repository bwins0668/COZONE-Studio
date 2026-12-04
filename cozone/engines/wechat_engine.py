"""微信公众号文章（mp.weixin.qq.com）原图、语音、嵌入式视频与正文提取引擎。"""
from __future__ import annotations

import html as _html
import re

from ..core.errors import NeedVerifyError, PermanentError
from .web_content import ContentEngineBase, ContentMediaItem, ContentPageResult

_DATA_SRC_RE = re.compile(r"""data-src=["'](https?://mmbiz\.qpic\.cn/[^"']+)["']""", re.I)
_VOICE_ID_RE = re.compile(r"""voice_encode_fileid=["']([A-Za-z0-9_=+-]+)["']""", re.I)
_MP4_RE = re.compile(r"""(?:url|video_url)\s*[:=]\s*["'](https?://[^"']+\.mp4[^"']*)["']""", re.I)


class WechatEngine(ContentEngineBase):
    name = "wechat"
    key = "wechat"
    label = "微信公众号"

    def extract(self, session, spec, em) -> ContentPageResult:
        _status, body, final_url = self.fetch_html(session, spec, em, spec.url)
        if any(tok in body for tok in ("环境异常", "secitptpage", "访问过于频繁")) and "js_content" not in body:
            raise NeedVerifyError("微信公众号触发频控或环境验证，请在「嗅探/工坊」中打开后继续")
        if any(tok in body for tok in ("该内容已被发布者删除", "此内容因违规无法查看", "已被发布者删除")):
            raise PermanentError("该微信文章已被删除或无法访问")

        m_title = re.search(r'(?:var\s+msg_title\s*=\s*["\']|property=["\']og:title["\'][^>]+content=["\'])([^"\']+)', body)
        title = _html.unescape(m_title.group(1)).strip() if m_title else "微信公众号文章"
        m_author = re.search(r'(?:var\s+nickname\s*=\s*["\']|id=["\']js_name["\'][^>]*>)([^"\'<]+)', body)
        author = _html.unescape(m_author.group(1)).strip() if m_author else "公众号"

        items: list[ContentMediaItem] = []
        seen: set[str] = set()
        for raw_img in _DATA_SRC_RE.findall(body):
            img_u = _html.unescape(raw_img).strip()
            if img_u not in seen:
                seen.add(img_u)
                items.append(ContentMediaItem(url=img_u, media_type="image", headers={"User-Agent": self.default_ua, "Referer": "https://mp.weixin.qq.com/"}))

        for vid in _VOICE_ID_RE.findall(body):
            audio_u = f"https://res.wx.qq.com/voice/getvoice?mediaid={vid}"
            if audio_u not in seen:
                seen.add(audio_u)
                items.append(ContentMediaItem(url=audio_u, filename=f"{vid[:12]}.mp3", media_type="audio", headers={"User-Agent": self.default_ua, "Referer": final_url}))

        for mp4 in _MP4_RE.findall(body):
            v_u = _html.unescape(mp4).replace("\\x26", "&").replace("\\/", "/")
            if v_u not in seen:
                seen.add(v_u)
                items.append(ContentMediaItem(url=v_u, media_type="video", headers={"User-Agent": self.default_ua, "Referer": final_url}))

        m_cont = re.search(r'id=["\']js_content["\'][^>]*>(.*?)</div>\s*(?:<script|</div>)', body, re.S)
        prose = re.sub(r"\s+", " ", _html.unescape(re.sub(r"<[^>]+>", " ", m_cont.group(1)))).strip() if m_cont else ""
        return ContentPageResult(title=title, author=author or title, text=prose, items=items)
