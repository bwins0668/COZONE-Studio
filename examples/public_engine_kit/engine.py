"""Minimal public single-post engine for invented, fixture-only .example hosts.

Copy and adapt after reviewing a real public API. This module does not register
itself, load third-party plugins, read credentials, solve challenges or follow
redirects. Product registration remains the existing static PlatformInfo path.
"""
from __future__ import annotations

import http.cookiejar
import json
import re
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlsplit

import requests

from cozone.core.errors import (
    EngineError, ErrorKind, IncompleteError, LocalError, PermanentError,
    RateLimitedError, TransientError, UnsupportedError,
)
from cozone.core.events import StopRequested
from cozone.core.models import LinkKind
from cozone.core.platforms import LinkRule
from cozone.core.worker import error_event_for
from cozone.engines.base import (
    Engine, MediaDownloader, caption_exists, date_check, is_dry_run, user_dir, write_caption,
)

KEY = "public_demo"
HOST = "gallery.example"
MEDIA_HOST = "media.gallery.example"
POST_RULE = LinkRule(r"/posts/([A-Za-z0-9-]{1,64})/?", "single", lower=False)
MAX_METADATA_BYTES = 1024 * 1024


@dataclass(frozen=True)
class DemoLink:
    ident: str
    url: str


def _url(value, host):
    try:
        parsed = urlsplit(str(value))
        if (parsed.scheme != "https" or parsed.hostname != host or parsed.port not in (None, 443)
                or parsed.username is not None or parsed.password is not None
                or parsed.query or parsed.fragment):
            raise ValueError("unsupported URL")
    except (ValueError, TypeError) as error:
        raise UnsupportedError("示例仅接受指定公开 HTTPS 链接，不接受凭据、参数或重定向") from error
    return parsed


def parse_demo_link(value) -> DemoLink:
    parsed = _url(value, HOST)
    match = re.fullmatch(POST_RULE.pattern, parsed.path)
    if not match:
        raise UnsupportedError("示例仅支持 /posts/<作品ID>，不支持主页、直播或登录页面")
    ident = match.group(1)
    return DemoLink(ident, f"https://{HOST}/posts/{ident}")


class _NoCookies(http.cookiejar.DefaultCookiePolicy):
    def set_ok(self, *args, **kwargs):
        return False

    def return_ok(self, *args, **kwargs):
        return False


def _public_session():
    # Deliberately independent of make_session/load_cookiejar/visitor state.
    session = requests.Session()
    session.trust_env = False
    session.max_redirects = 0
    session.cookies.set_policy(_NoCookies())
    session.headers["User-Agent"] = "COZONE public-engine-example/1"
    return session


def _read_metadata(session, link, spec, em):
    try:
        with session.get(f"https://{HOST}/api/public/posts/{link.ident}",
                         timeout=spec.options.timeout, stream=True, allow_redirects=False) as response:
            status = response.status_code
            if status == 429:
                raise RateLimitedError("公开接口限流；示例立即停止，不重试或绕过")
            if status == 404:
                raise PermanentError("公开作品不存在")
            if status in (401, 403) or 300 <= status < 400:
                raise UnsupportedError("公开模板不处理登录、访问验证或重定向内容")
            if status >= 500:
                raise TransientError("公开接口暂时不可用")
            if status != 200:
                raise PermanentError("公开接口拒绝此请求")
            raw = bytearray()
            for chunk in response.iter_content(64 * 1024):
                em.control.check()
                raw.extend(chunk)
                if len(raw) > MAX_METADATA_BYTES:
                    raise UnsupportedError("公开元数据超出示例的大小上限")
            data = json.loads(raw.decode("utf-8"))
    except requests.RequestException as error:
        raise TransientError("公开元数据请求失败；未尝试登录或其他访问方式") from error
    except (UnicodeError, json.JSONDecodeError) as error:
        raise TransientError("公开元数据格式无效") from error
    if not isinstance(data, dict) or data.get("schema") != 1:
        raise TransientError("公开元数据缺少 schema=1")
    if data.get("visibility") != "public":
        raise UnsupportedError("示例明确拒绝非公开作品，不读取或尝试账号")
    if data.get("id") != link.ident:
        raise TransientError("公开接口返回的作品身份与原链接不同")
    author = data.get("author")
    day = data.get("date")
    if not isinstance(author, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,60}", author):
        raise TransientError("公开作者标识无效")
    try:
        if not isinstance(day, str) or not re.fullmatch(r"[0-9]{8}", day):
            raise ValueError("invalid date")
        datetime.strptime(day, "%Y%m%d")
    except ValueError as error:
        raise TransientError("公开日期无效") from error
    media = data.get("media")
    if not isinstance(media, list) or not 1 <= len(media) <= 10:
        raise UnsupportedError("示例每个公开作品只接受1至10张图片，不实现分页")
    for item in media:
        if not isinstance(item, dict) or item.get("kind") != "image":
            raise UnsupportedError("示例未实现视频、直播或其他媒体类型")
        parsed = _url(item.get("url"), MEDIA_HOST)
        if not re.fullmatch(r"/assets/[A-Za-z0-9-]{1,80}\.png", parsed.path):
            raise UnsupportedError("示例媒体地址不属于固定公开资源路径")
    return data


class PublicDemoEngine(Engine):
    name = KEY

    def run(self, spec, em):
        if spec.platform != KEY or spec.kind != LinkKind.SINGLE.value:
            raise UnsupportedError("公开示例只接受 public_demo 的单个作品任务")
        link = parse_demo_link(spec.url)
        em.control.check()
        if not spec.options.images or spec.options.max_items == 0:
            em.log("本次没有选中示例支持的图片内容，未请求接口")
            return
        with _public_session() as session:
            data = _read_metadata(session, link, spec, em)
            if date_check(data["date"], spec.options) != 0:
                em.log("作品不在所选日期范围内")
                return
            em.control.check()
            folder = user_dir(spec, data["author"])
            stem = f"{data['date']}_{link.ident}"
            paths = []
            rate_limited = False

            def refuse_media_rate_limit(response, **_kwargs):
                nonlocal rate_limited
                if response.status_code == 429:
                    rate_limited = True
                    # A hook raises before the downloader enters its response
                    # context, so close this rejected response here.
                    response.close()
                    raise RateLimitedError("公开媒体限流；示例立即停止，不重试或绕过")

            session.hooks["response"].append(refuse_media_rate_limit)
            for index, item in enumerate(data["media"], 1):
                em.control.check()
                target = folder / f"{stem}_{index}.png"
                paths.append(target)
                # Admit the next image only after this one's owned pool ends.
                # Keep the SDK's real skip, size-cap, dry-run and file accounting;
                # its retries value counts the initial attempt.
                downloader = MediaDownloader(spec, em, session=session, retries=1)
                try:
                    downloader.add(item["url"], target)
                finally:
                    downloader.wait()
                if rate_limited:
                    raise RateLimitedError("公开媒体限流；示例立即停止，不请求后续图片")
            em.control.check()
            if em.fail:
                raise IncompleteError("部分图片未保存成功；不把列表当作已完整完成")
            if (spec.options.captions and not is_dry_run(spec) and any(p.is_file() for p in paths)
                    and not caption_exists(folder / f"{stem}.txt")):
                if not write_caption(folder, stem, platform=KEY, author=data["author"], date=data["date"],
                                     url=link.url, title=str(data.get("title") or ""),
                                     text=str(data.get("text") or "")):
                    raise LocalError("媒体已保存，但文案写入失败，请核对本机下载目录", local="root")


def emit_example_attempt(spec, em):
    """Fixture harness using the real worker error-event mapper, without registry injection.

    Production code calls Engine.run through core.worker. This small harness exists
    only so a contributor can run the unregistered example and inspect its protocol.
    Programming errors remain exceptions, so a broken example cannot fake success.
    """
    try:
        PublicDemoEngine().run(spec, em)
    except StopRequested:
        em.done(stopped=True)
        return "stopped"
    except EngineError as error:
        if error.kind == ErrorKind.INCOMPLETE:
            em.incomplete = True
        em.error(**error_event_for(error, KEY))
        em.done()
        return error.kind.value
    em.done()
    return "ok"
