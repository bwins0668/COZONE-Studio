"""Pure-Python, zero-eval, SSRF-hardened declarative Legado 3.0 book-source engine.

Supports declarative HTML/XML/JSON extraction rules (`@css:`, classic Legado Jsoup
chains, XPath, JSONPath, `##regex##replace` post-processing, safe AST arithmetic URL
templates, GBK/UTF-8 POST/GET requests, smart lazy-cover attributes, multi-page TOC
pagination, and multi-page chapter stitching) without executing any untrusted JS.
"""
from __future__ import annotations

import ast
import atexit
import codecs
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass, field
import hashlib
import html
from html.parser import HTMLParser
import http.cookiejar
import inspect
import ipaddress
import json
import re
import socket
import sys
import threading
import time
from typing import Any, Callable
from urllib.parse import quote, urljoin, urlsplit, urlunsplit

import charset_normalizer
import requests
from requests.adapters import HTTPAdapter

try:
    from .ebook_ast import BlockNode, BookMetadata, ChapterNode, normalize_category_key
except ImportError:  # pragma: no cover - bootstrap fallback if imported in isolation

    def normalize_category_key(raw_kind: str) -> str:
        text = str(raw_kind or "").strip()
        for key, tokens in (
            ("xuanhuan", ("玄幻", "奇幻", "魔幻")),
            ("xianxia", ("武侠", "仙侠", "修真")),
            ("dushi", ("都市", "言情", "现言", "古言", "青春", "耽美")),
            ("lishi", ("历史", "军事", "架空", "传记")),
            ("kehuan", ("科幻", "悬疑", "推理", "灵异", "末世")),
            ("qingxs", ("游戏", "竞技", "网游", "轻小说", "二次元", "同人")),
            ("classic", ("古典", "国学", "古籍", "诗词", "文言", "史书")),
            ("academic", ("学术", "计算机", "编程", "科学", "教材", "论文", "经济")),
            ("literature", ("出版", "名著", "文学", "散文", "小说")),
        ):
            if text == key or any(tok in text for tok in tokens):
                return key
        return "literature"

    @dataclass
    class BlockNode:  # type: ignore[no-redef]
        kind: str = "p"
        text: str = ""
        level: int = 0
        image_href: str = ""
        spans: tuple[Any, ...] = ()

    @dataclass
    class ChapterNode:  # type: ignore[no-redef]
        index: int
        title: str
        content_text: str = ""
        content_html: str = ""
        level: int = 1
        source_url: str = ""
        href: str = ""
        word_count: int = 0
        blocks: list[BlockNode] = field(default_factory=list)

        def __post_init__(self) -> None:
            if self.word_count <= 0 and self.content_text:
                self.word_count = len(re.sub(r"\s+", "", self.content_text))

    @dataclass
    class BookMetadata:  # type: ignore[no-redef]
        title: str
        authors: tuple[str, ...] = ()
        book_id: str = ""
        subtitle: str = ""
        isbn: str = ""
        language: str = "zh"
        publisher: str = ""
        pub_year: str = ""
        category: str = ""
        description: str = ""
        source_id: str = ""
        source_name: str = ""
        source_url: str = ""
        cover_url: str = ""
        cover_bytes: bytes = b""
        cover_mime: str = "image/jpeg"
        format_hint: str = "epub"


FetchFn = Callable[
    [str, str, dict[str, str], bytes | None, float, str | None],
    tuple[int, str, bytes, dict[str, str]],
]

MAX_REDIRECT_HOPS = 5
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
MAX_COVER_BYTES = 8 * 1024 * 1024
MIN_COVER_BYTES = 600
MAX_DOM_NODES = 160_000
MAX_DOM_DEPTH = 128
MAX_TOC_PAGES = 30
MAX_CHAPTER_SUBPAGES = 12
WIN32_CREATE_NO_WINDOW = 0x08000000
ALLOW_EXTERNAL_JS_SUBPROCESS = False
ZERO_VISIBLE_SUBPROCESS_WINDOW = True
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_VOID_TAGS: frozenset[str] = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "keygen", "link", "meta", "param", "source", "track", "wbr",
})
_BLOCK_BREAK_TAGS: frozenset[str] = frozenset({
    "p", "div", "section", "article", "blockquote", "pre", "li",
    "tr", "dt", "dd", "h1", "h2", "h3", "h4", "h5", "h6", "hr",
})
_P_AUTOCLOSE_TRIGGERS: frozenset[str] = frozenset({
    "address", "article", "aside", "blockquote", "details", "div", "dl",
    "fieldset", "figcaption", "figure", "footer", "form", "h1", "h2",
    "h3", "h4", "h5", "h6", "header", "hr", "main", "nav", "ol", "p",
    "pre", "section", "table", "ul",
})
_FORBIDDEN_HOST_SUFFIXES: tuple[str, ...] = (
    ".localhost", ".local", ".internal", ".arpa", ".home", ".lan",
)
_JS_BLOCK_RE = re.compile(r"<\s*js\b[^>]*>.*?(?:<\s*/\s*js\s*>|$)", re.IGNORECASE | re.DOTALL)
_AT_JS_RE = re.compile(r"@js\s*:", re.IGNORECASE)
_SCRIPT_SCHEME_RE = re.compile(r"^\s*(?:javascript|vbscript)\s*:", re.IGNORECASE)
_META_CHARSET_RE = re.compile(
    br"""<meta\b[^>]*?charset\s*=\s*["']?\s*([A-Za-z0-9._-]+)""",
    re.IGNORECASE,
)
_HEADER_CHARSET_RE = re.compile(r"charset\s*=\s*([A-Za-z0-9._-]+)", re.IGNORECASE)
_PLACEHOLDER_COVER_RE = re.compile(
    r"(?:^|/)(?:no[-_]?cover|no[-_]?pic|no[-_]?img|noimage|default(?:[-_]?cover)?|"
    r"blank|spacer|empty|lazyload|loading)(?:[-_a-z0-9]*)\.(?:jpe?g|png|gif|webp|svg)(?:$|[?#])"
    r"|/(?:nocover|nopic)\b|^data:image/",
    re.IGNORECASE,
)
_LAZY_IMG_ATTRS: tuple[str, ...] = (
    "data-original",
    "data-src",
    "data-lazy-src",
    "data-lazy",
    "data-echo",
    "data-url",
    "data-cover",
    "src",
)
_ZERO_WIDTH_SPAM_RE = re.compile(r"[\u200b\u200c\u200d\u2060\ufeff\u00ad]+")
_AD_LINE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^[\(（【\[]?\s*(?:本章完|全文完|本卷完|未完待续(?:\.{0,6}|…{0,2}))\s*[\)）】\]]?$"),
    re.compile(r"^(?:请记住本书首发域名|天才一秒记住本站地址|一秒记住【[^】]{1,30}】|笔趣阁手机版阅读网址|记住本站网址).*$"),
    re.compile(r"^(?:最新网址|永久网址|本站网址|手机阅读地址|备用网址|手机版访问|永久地址|手机站地址)\s*[:：]\s*\S+.*$"),
    re.compile(r"^喜欢《[^》]{1,40}》请大家收藏.*$"),
    re.compile(r"^(?:章节错误|内容错误|报错章)[,，]?\s*(?:点此报送|请举报|请点击).*$"),
    re.compile(r"^正在手打中[,，]?\s*请稍等片刻.*$"),
    re.compile(r"^(?:内容更新后[,，]?\s*)?请重新刷新页面[,，]?\s*即可获取最新更新.*$"),
    re.compile(r"^[\(（【\[]?\s*本章未完[,，]?\s*(?:请点击下一页(?:继续阅读)?|请翻页|点击下一页继续阅读)\s*[\)）】\]]?[。!！]*$"),
    re.compile(r"^(?:网页版章节内容慢|手机用户请浏览|请下载.{1,20}app阅读最新内容|手机站全新改版升级地址).*$", re.IGNORECASE),
    re.compile(r"^(?:小提示|温馨提示)\s*[:：]\s*(?:按回车|方向键|请收藏|如果章节错误|看书|本站).*$"),
    re.compile(r"^(?:快捷键|方向键左右|按左右键|按\s*enter\s*键).*翻页.*$", re.IGNORECASE),
    re.compile(r"^(?:提供无弹窗全文字在线阅读|无弹窗免费阅读|最快更新.*最新章节|更新最快.*小说网).*$"),
    re.compile(r"^(?:求收藏|求推荐票|求月票|加入书签|投推荐票|推荐本书|返回书页|章节目录|上一章|下一章|返回目录)(?:\s*[/|｜·]\s*(?:求收藏|求推荐票|求月票|加入书签|投推荐票|推荐本书|返回书页|章节目录|上一章|下一章|返回目录))*$"),
    re.compile(r"^(?:本书首发来自|首发网站|最新章节请访问|全文免费阅读请访问)\s*[:：]?\s*\S+.*$"),
    re.compile(
        r"^[\(（\[【]?\s*(?:https?://)?(?:www\.|m\.|wap\.)?[a-z0-9-]+\."
        r"(?:com|net|org|cn|cc|la|me|info|tv|co|xyz|top|vip|tw|hk|io|invalid)"
        r"(?:/[^\s\)）\]】]*)?\s*[\)）\]】]?$",
        re.IGNORECASE,
    ),
)
_INLINE_AD_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"[\(（\[【]\s*(?:https?://)?(?:www\.|m\.|wap\.)?[a-z0-9-]+\."
        r"(?:com|net|org|cn|cc|la|me|info|tv|co|xyz|top|vip|tw|hk|io|invalid)"
        r"(?:/[^\s\)）\]】]*)?\s*[\)）\]】]",
        re.IGNORECASE,
    ),
    re.compile(r"[\(（【\[]\s*本章未完[,，]?\s*(?:请点击下一页(?:继续阅读)?|请翻页|点击下一页继续阅读)\s*[\)）】\]]"),
    re.compile(r"[\(（【\[]\s*本章完\s*[\)）】\]]"),
    re.compile(r"(?:请记住本书首发域名|天才一秒记住本站地址)\s*[:：]?\s*[A-Za-z0-9._/:%-]+[。!！]?"),
    re.compile(r"一秒记住【[^】]{1,30}】[^。\n]{0,40}(?:免费阅读|无弹窗|小说网)[^。\n]{0,12}[。!！]?"),
    re.compile(r"手机用户请浏览\s*\S+\s*阅读[,，]?更优质的阅读体验[。!！]?"),
    re.compile(r"网页版章节内容慢[,，]?请下载\S+阅读最新内容[。!！]?"),
    re.compile(r"正在手打中[,，]?请稍等片刻[,，]?内容更新后[,，]?请重新刷新页面[,，]?即可获取最新更新[。!！]?"),
)
_HARD_PAYWALL_RE = re.compile(
    r"试读(?:已)?结束|请登录(?:后)?(?:继续)?阅读|订阅本章|购买本章|本章为\s*VIP|"
    r"VIP\s*章节(?:需要|请)?订阅|付费章节|充值后(?:继续)?阅读|"
    r"网页可能只提供片段|网页字体有变化|请前往.*官方阅读",
    re.IGNORECASE,
)
_LATIN1_MOJIBAKE_RE = re.compile(
    r"(?:[ÃÂâïåæçèéä][\x80-\xbf]|Ã[¤¥¦§¨©ª«¬­®¯°±²³´µ¶·¸¹º»¼½¾¿])"
)
_GBK_MOJIBAKE_CHARS: frozenset[str] = frozenset(
    "锛銆鈥鐨鏄鍦绗绔娴鍥鍙缁鐢鎴璇寮鍐鎮鍓灏鍒锘锟拷"
)
_NORMAL_CN_PUNCT_CHARS: frozenset[str] = frozenset("，。、：；？！“”‘’《》【】（）")
_JSON_ERROR_ENVELOPE_RE = re.compile(
    r'^\s*\{\s*"(?:code|status|error|err|errno|msg|message)"\s*:',
    re.IGNORECASE,
)
_JS_DUMP_MARKERS_RE = re.compile(
    r"\b(?:function\s*\(|var\s+_0x|window\.location|document\.write|document\.cookie|eval\s*\(|return\s+false;)",
    re.IGNORECASE,
)
_HTML_TITLE_RE = re.compile(r"<title\b[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_HTML_TAG_STRIP_RE = re.compile(r"<[^>]+>")
_HTML_SCRIPT_STYLE_STRIP_RE = re.compile(
    r"<(head|title|script|style|noscript)\b[^>]*>.*?</\1\s*>",
    re.IGNORECASE | re.DOTALL,
)
_ANTIBOT_HTML_ACTIVE_RE = re.compile(
    r"/cdn-cgi/l/chk_jschl|"
    r"/cdn-cgi/challenge-platform/h/|"
    r"\bcf_chl_opt\b|\b_cf_chl_tk\b|\b__cf_chl_(?:rt_|f_)?tk\b|window\._cf_chl|"
    r"\bcf-browser-verification\b|\bcf-challenge-running\b|\bcf-turnstile\b|"
    r"\bcf-error-overview\b|\bcf-im-under-attack\b|"
    r"""id\s*=\s*["'](?:challenge-form|challenge-running|challenge-stage|challenge-error-text|cf-wrapper|cf-error-details|waf_nc_h5)["']|"""
    r"""class\s*=\s*["'][^"']*\b(?:g-recaptcha|h-captcha|cf-turnstile|cf-browser-verification)\b[^"']*["']|"""
    r"""name\s*=\s*["'](?:jschl_vc|jschl_answer)["']|"""
    r"\bddos-guard\b|\bacw_sc__v2\b|\baliyun_waf\b|\bsafeline_waf\b",
    re.IGNORECASE,
)
_ANTIBOT_HTML_PASSIVE_RE = re.compile(
    r"/cdn-cgi/challenge-platform|challenges\.cloudflare\.com",
    re.IGNORECASE,
)
_ANTIBOT_HTML_STRONG_RE = _ANTIBOT_HTML_ACTIVE_RE
_ANTIBOT_TITLE_STRONG_RE = re.compile(
    r"just\s+a\s+moment|"
    r"attention\s+required!\s*\|\s*cloudflare|"
    r"please\s+wait\.{0,3}\s*\|\s*cloudflare|"
    r"checking\s+your\s+browser|"
    r"verify\s+you\s+are\s+human|"
    r"(?:bot|human)\s+verification|"
    r"ddos-guard|ddos\s+protection|"
    r"error\s+(?:1020|52[0-6])\b|"
    r"429\s+too\s+many\s+requests|"
    r"安全验证|人机验证|访问验证|网站防火墙|百度安全验证|正在检查您的浏览器|网站安全狗|宝塔防火墙|云锁|加速乐",
    re.IGNORECASE,
)
_ERROR_TITLE_SHELL_RE = re.compile(
    r"\b(?:403\s+forbidden|404\s+not\s+found|429\s+too\s+many\s+requests|500\s+internal\s+server\s+error|"
    r"502\s+bad\s+gateway|503\s+service(?:\s+temporarily)?\s+unavailable|"
    r"504\s+gateway\s+time-?out|access\s+denied|security\s+check|one\s+more\s+step)\b",
    re.IGNORECASE,
)
_ANTIBOT_TEXT_STRONG_RE = re.compile(
    r"checking\s+your\s+browser\s+before\s+accessing|"
    r"checking\s+if\s+the\s+site\s+connection\s+is\s+secure|"
    r"needs\s+to\s+review\s+the\s+security\s+of\s+your\s+connection|"
    r"performing\s+security\s+verification|"
    r"this\s+website\s+uses\s+a\s+security\s+service\s+to\s+protect\s+itself|"
    r"sorry,\s*you\s+have\s+been\s+blocked|"
    r"enable\s+javascript\s+and\s+cookies\s+to\s+continue|"
    r"ddos\s+protection\s+by\s+cloudflare|"
    r"performance\s*(?:&amp;|&)\s*security\s+by\s+cloudflare|"
    r"cloudflare\s+ray\s+id|"
    r"why\s+do\s+i\s+have\s+to\s+complete\s+a\s+captcha|"
    r"please\s+stand\s+by,\s*while\s+we\s+are\s+checking\s+your\s+browser|"
    r"verify\s+you\s+are\s+human\s+by\s+completing\s+the\s+action|"
    r"just\s+a\s+moment\.\.\.|"
    r"\bcf-browser-verification\b|\bcf_chl_opt\b|"
    r"正在检测您的浏览器|正在检查您的浏览器|请完成安全验证|请完成人机验证|请开启\s*javascript|请启用\s*javascript|"
    r"系统检测到异常访问|网站防火墙(?:已)?拦截|访问频率过快.*验证|百度安全验证",
    re.IGNORECASE,
)
_ERROR_SHELL_TEXT_RE = re.compile(
    r"(?:^|\n)\s*(?:403\s+forbidden|404\s+not\s+found|429\s+too\s+many\s+requests|500\s+internal\s+server\s+error|"
    r"502\s+bad\s+gateway|503\s+service(?:\s+temporarily)?\s+unavailable|"
    r"504\s+gateway\s+time-?out|access\s+denied|bad\s+gateway|"
    r"service\s+(?:temporarily\s+)?unavailable|gateway\s+time-?out|"
    r"error\s+(?:1020|52[0-6]))\b|"
    r"(?:^|\n)\s*(?:nginx|openresty|apache|cloudflare|microsoft-iis)(?:/[0-9.]+)?\s*(?:$|\n)|"
    r"^(?:页面不存在|您访问的页面不存在|未找到该页面|章节不存在|该章节不存在|此章节已被删除|章节审核中|"
    r"章节内容丢失|章节内容为空|内容已被屏蔽|暂无内容|内容加载失败|加载失败[,，]?请刷新|请刷新重试|"
    r"本章内容正在加载(?:中)?|正在加载中[,，]?请稍候|服务器内部错误|"
    r"系统维护中|站点维护中|服务暂时不可用|拒绝访问)[！!。.\s…]*$",
    re.IGNORECASE,
)
_NON_WORD_ONLY_RE = re.compile(r"^[\W_]+$", re.UNICODE)
_NEXT_PAGE_LABEL_RE = re.compile(r"^(?:下一页|下页|下一頁|next(?:\s+page)?|>|»)$", re.IGNORECASE)
_STOP_CHAPTER_NAV_RE = re.compile(r"^(?:下一[章节回篇]|上一[章节回页頁]|返回目录|章节目录|目录|书签|加入书架)$")


@dataclass
class LegadoBookHit:
    source_id: str
    source_name: str
    title: str
    author: str = ""
    book_url: str = ""
    cover_url: str = ""
    kind: str = ""
    intro: str = ""
    latest_chapter: str = ""


@dataclass
class LegadoChapterRef:
    index: int
    title: str
    url: str


def _accepts_kwarg(fn: Any, kw_name: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return True
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD or param.name == kw_name:
            return True
    return False


def hidden_subprocess_kwargs(
    kwargs: Mapping[str, Any] | None = None,
    *,
    existing_flags: int = 0,
    target_fn: Any = None,
) -> dict[str, Any]:
    """Enforce ``CREATE_NO_WINDOW`` + hidden ``STARTUPINFO`` for any Windows external helper call.

    ``ebook_legado_engine`` itself is strictly pure-Python and never executes JS or spawns
    subprocesses; this helper enforces the zero-visible-window invariant for any future or
    downstream helper invocation while staying compatible with narrow test mocks.
    """
    out: dict[str, Any] = dict(kwargs or {})
    merged = int(out.pop("creationflags", 0) or 0) | int(existing_flags or 0)
    if sys.platform == "win32":
        import subprocess as _sp

        no_win_flag = int(getattr(_sp, "CREATE_NO_WINDOW", WIN32_CREATE_NO_WINDOW))
        merged |= no_win_flag
        if target_fn is None or _accepts_kwarg(target_fn, "creationflags"):
            out["creationflags"] = merged
        if target_fn is None or _accepts_kwarg(target_fn, "startupinfo"):
            si_cls = getattr(_sp, "STARTUPINFO", None)
            if callable(si_cls):
                si = out.get("startupinfo")
                if si is None:
                    si = si_cls()
                startf_use = int(getattr(_sp, "STARTF_USESHOWWINDOW", 0x00000001))
                sw_hide = int(getattr(_sp, "SW_HIDE", 0))
                si.dwFlags = int(getattr(si, "dwFlags", 0) or 0) | startf_use
                si.wShowWindow = sw_hide
                out["startupinfo"] = si
        if "stdin" not in out and (target_fn is None or _accepts_kwarg(target_fn, "stdin")):
            out["stdin"] = _sp.DEVNULL
    elif merged and (target_fn is None or _accepts_kwarg(target_fn, "creationflags")):
        out["creationflags"] = merged
    return out


def _check_cancel(cancel: Callable[[], bool] | None) -> None:
    if cancel is not None and cancel():
        raise InterruptedError("电子书请求已取消")


def _ip_is_strictly_global(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None and not _ip_is_strictly_global(addr.ipv4_mapped):
            return False
        if addr.sixtofour is not None and not _ip_is_strictly_global(addr.sixtofour):
            return False
        if addr.teredo is not None:
            server_ip, client_ip = addr.teredo
            if not (_ip_is_strictly_global(server_ip) and _ip_is_strictly_global(client_ip)):
                return False
    return bool(
        addr.is_global
        and not (
            addr.is_private
            or addr.is_loopback
            or addr.is_link_local
            or addr.is_multicast
            or addr.is_reserved
            or addr.is_unspecified
        )
    )


def _validate_url_syntax_and_host(url: str) -> tuple[str, str, int]:
    if not isinstance(url, str):
        raise ValueError("URL 必须为字符串")
    cleaned = url.strip()
    if not cleaned or len(cleaned) > 8192:
        raise ValueError("URL 为空或超过长度上限")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ValueError("URL 包含控制字符")

    parsed = urlsplit(cleaned)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"不支持的 URL 协议: {scheme or '<empty>'}")
    if parsed.username is not None or parsed.password is not None or "@" in (parsed.netloc or ""):
        raise ValueError("拒绝包含凭据的 URL")

    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("URL 端口无效") from exc
    if port is not None and not (1 <= port <= 65535):
        raise ValueError("URL 端口超出范围")

    raw_host = (parsed.hostname or "").strip()
    if not raw_host or "%" in raw_host:
        raise ValueError("URL 主机名无效")
    host = raw_host.lower().rstrip(".")
    if not host:
        raise ValueError("URL 主机名为空")
    if host == "localhost" or host.endswith(_FORBIDDEN_HOST_SUFFIXES):
        raise ValueError(f"拒绝访问内网或保留主机: {host}")

    # Direct IP literal fast check (catches 127.0.0.1, ::1, 169.254.169.254, 10.x, etc. even offline).
    try:
        literal_ip = ipaddress.ip_address(host)
    except ValueError:
        literal_ip = None
    if literal_ip is not None and not _ip_is_strictly_global(literal_ip):
        raise ValueError(f"拒绝访问非公网 IP: {host}")

    # Also reject numeric single-integer IPv4 obfuscation like http://2130706433/
    if re.fullmatch(r"[0-9]+", host) or re.fullmatch(r"0x[0-9a-f]+", host):
        raise ValueError(f"拒绝非标准整数主机名: {host}")

    safe_path = quote(parsed.path, safe="/%:@!$&'()*+,;=-._~") if " " in parsed.path else parsed.path
    safe_query = parsed.query.replace(" ", "%20") if " " in parsed.query else parsed.query
    normalized = urlunsplit((scheme, parsed.netloc, safe_path, safe_query, ""))
    return normalized, host, port or (443 if scheme == "https" else 80)


def validate_public_http_url(url: str) -> str:
    """Validate an http(s) URL and verify every DNS-resolved IP is strictly global."""
    normalized, host, port = _validate_url_syntax_and_host(url)
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError(f"无法解析主机名 {host}: {exc}") from exc
    if not infos:
        raise ValueError(f"主机名未返回任何 IP: {host}")

    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            raise ValueError(f"无效套接字地址: {host}")
        ip_raw = str(sockaddr[0])
        if "%" in ip_raw:
            raise ValueError(f"拒绝作用域链路本地地址: {ip_raw}")
        try:
            ip_obj = ipaddress.ip_address(ip_raw)
        except ValueError as exc:
            raise ValueError(f"解析出无效 IP {ip_raw}") from exc
        if not _ip_is_strictly_global(ip_obj):
            raise ValueError(f"SSRF 拦截：主机 {host} 解析到非公网地址 {ip_raw}")
    return normalized


MAX_HOST_SESSION_POOLS = 96
_SESSION_POOL_LOCK = threading.Lock()
_HOST_SESSION_POOLS: OrderedDict[tuple[str, str, int, str], requests.Session] = OrderedDict()


def _origin_pool_key(url: str, proxy: str | None = None) -> tuple[str, str, int, str]:
    parsed = urlsplit((url or "").strip())
    scheme = (parsed.scheme or "https").lower()
    host = (parsed.hostname or "default").strip().lower().rstrip(".") or "default"
    try:
        port = parsed.port or (443 if scheme == "https" else 80)
    except ValueError:
        port = 443 if scheme == "https" else 80
    return (scheme, host, int(port), str(proxy or "").strip())


def get_pooled_http_session(url: str, proxy: str | None = None) -> requests.Session:
    """Return a thread-safe per-origin Keep-Alive ``requests.Session`` with zero cookie persistence."""
    key = _origin_pool_key(url, proxy)
    evicted: list[requests.Session] = []
    with _SESSION_POOL_LOCK:
        sess = _HOST_SESSION_POOLS.get(key)
        if sess is not None:
            _HOST_SESSION_POOLS.move_to_end(key)
            return sess
        sess = requests.Session()
        sess.trust_env = False
        sess.cookies.set_policy(http.cookiejar.DefaultCookiePolicy(allowed_domains=[]))
        adapter = HTTPAdapter(pool_connections=4, pool_maxsize=12, max_retries=0)
        sess.mount("https://", adapter)
        sess.mount("http://", adapter)
        _HOST_SESSION_POOLS[key] = sess
        while len(_HOST_SESSION_POOLS) > MAX_HOST_SESSION_POOLS:
            _, old_sess = _HOST_SESSION_POOLS.popitem(last=False)
            evicted.append(old_sess)
    for old in evicted:
        try:
            old.close()
        except Exception:
            pass
    return sess


def pooled_http_session_keys() -> list[tuple[str, str, int, str]]:
    """Return active per-origin Keep-Alive session pool keys (diagnostic/testing helper)."""
    with _SESSION_POOL_LOCK:
        return list(_HOST_SESSION_POOLS.keys())


def clear_pooled_http_sessions() -> None:
    """Close and clear all cached per-origin Keep-Alive HTTP sessions."""
    with _SESSION_POOL_LOCK:
        sessions = list(_HOST_SESSION_POOLS.values())
        _HOST_SESSION_POOLS.clear()
    for sess in sessions:
        try:
            sess.close()
        except Exception:
            pass


atexit.register(clear_pooled_http_sessions)


def _default_http_fetch(
    url: str,
    method: str,
    headers: dict[str, str],
    body_bytes: bytes | None,
    timeout: float,
    proxy: str | None,
    *,
    max_bytes: int = MAX_RESPONSE_BYTES,
    cancel: Callable[[], bool] | None = None,
) -> tuple[int, str, bytes, dict[str, str]]:
    current_url = url
    cur_method = (method or "GET").upper()
    cur_body = body_bytes if cur_method in ("POST", "PUT", "PATCH") else None
    cur_headers = dict(headers or {})
    proxies = {"http": proxy, "https": proxy} if proxy else None

    for hop in range(MAX_REDIRECT_HOPS + 1):
        _check_cancel(cancel)
        current_url = validate_public_http_url(current_url)
        session = get_pooled_http_session(current_url, proxy=proxy)
        connect_to = min(max(float(timeout), 1.0), 6.5)
        read_to = max(float(timeout), 1.0)
        resp = session.request(
            cur_method,
            current_url,
            headers=cur_headers,
            data=cur_body,
            timeout=(connect_to, read_to),
            allow_redirects=False,
            stream=True,
            proxies=proxies,
        )
        try:
            status = int(resp.status_code)
            if status in (301, 302, 303, 307, 308):
                location = (resp.headers.get("Location") or "").strip()
                if not location:
                    resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                    return status, current_url, b"", resp_headers
                if hop >= MAX_REDIRECT_HOPS:
                    raise ValueError(f"重定向次数超过上限 ({MAX_REDIRECT_HOPS})")
                next_url = urljoin(current_url, location)
                next_url = validate_public_http_url(next_url)
                if status in (301, 302, 303) and cur_method != "HEAD":
                    cur_method = "GET"
                    cur_body = None
                    cur_headers = {
                        k: v
                        for k, v in cur_headers.items()
                        if k.lower() not in ("content-type", "content-length")
                    }
                if urlsplit(next_url).netloc.lower() != urlsplit(current_url).netloc.lower():
                    cur_headers = {
                        k: v
                        for k, v in cur_headers.items()
                        if k.lower() not in ("host", "origin", "cookie", "authorization")
                    }
                current_url = next_url
                continue

            chunks: list[bytes] = []
            total = 0
            for chunk in resp.iter_content(chunk_size=32768):
                _check_cancel(cancel)
                if not chunk:
                    continue
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError(f"响应体超过大小上限 ({max_bytes} bytes)")
                chunks.append(chunk)
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            return status, current_url, b"".join(chunks), resp_headers
        finally:
            resp.close()
    raise ValueError("HTTP 重定向异常终止")


def _normalize_encoding_name(name: str) -> str:
    raw = (name or "").strip().lower().replace("_", "-")
    if not raw:
        return "utf-8"
    if raw in ("gbk", "gb2312", "gb-2312", "cp936", "ms936", "gb18030"):
        return "gb18030"
    if raw in ("utf8", "utf-8"):
        return "utf-8"
    try:
        return codecs.lookup(raw).name
    except LookupError:
        return "utf-8"


def _query_encoding_name(name: str) -> str:
    raw = (name or "").strip().lower().replace("_", "-")
    if raw in ("gbk", "gb2312", "gb-2312", "cp936"):
        return "gbk"
    if raw == "gb18030":
        return "gb18030"
    try:
        return codecs.lookup(raw).name
    except LookupError:
        return "utf-8"


def _looks_like_utf8_as_gbk_mojibake(text: str) -> bool:
    if not text:
        return False
    if text.count("锟斤拷") >= 2:
        return True
    non_ws = re.sub(r"\s+", "", text)
    if len(non_ws) < 12:
        return False
    moji_hits = sum(1 for ch in non_ws if ch in _GBK_MOJIBAKE_CHARS)
    if moji_hits < 6:
        return False
    ratio = moji_hits / len(non_ws)
    if ratio < 0.08:
        return False
    cn_punct = sum(1 for ch in non_ws if ch in _NORMAL_CN_PUNCT_CHARS)
    return cn_punct == 0 or moji_hits >= cn_punct * 3


def decode_response_bytes(
    raw: bytes,
    resp_headers: dict[str, str] | None = None,
    hint_charset: str = "",
) -> str:
    """Decode web-novel HTML/JSON bytes reliably across UTF-8, GBK/GB18030, and Big5."""
    if not raw:
        return ""
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig", errors="replace")
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace")

    def _try_decode_prefer_clean(enc_name: str) -> str | None:
        norm = _normalize_encoding_name(enc_name)
        try:
            decoded = raw.decode(norm)
        except UnicodeDecodeError:
            return None
        # Guard against mislabeled `<meta charset="gbk">` or header on UTF-8 bytes
        if norm == "gb18030" and _looks_like_utf8_as_gbk_mojibake(decoded):
            try:
                utf8_cand = raw.decode("utf-8")
            except UnicodeDecodeError:
                return decoded
            if not _looks_like_utf8_as_gbk_mojibake(utf8_cand):
                return utf8_cand
        return decoded

    # 1. Explicit non-ISO-8859-1 header charset
    if resp_headers:
        ctype = resp_headers.get("content-type") or resp_headers.get("Content-Type") or ""
        m_hdr = _HEADER_CHARSET_RE.search(ctype)
        if m_hdr:
            hdr_enc = m_hdr.group(1).strip().lower()
            if hdr_enc not in ("iso-8859-1", "latin1", "latin-1"):
                cand = _try_decode_prefer_clean(hdr_enc)
                if cand is not None:
                    return cand

    # 2. HTML <meta charset=...> declaration in head prefix (fall through on mismatch instead of U+FFFD flood)
    meta_enc_norm = ""
    m_meta = _META_CHARSET_RE.search(raw[:4096])
    if m_meta:
        meta_enc_norm = _normalize_encoding_name(m_meta.group(1).decode("ascii", errors="ignore"))
        cand = _try_decode_prefer_clean(meta_enc_norm)
        if cand is not None:
            return cand

    # 3. Strict UTF-8 (valid multi-byte UTF-8 almost never false-matches GBK prose)
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        pass

    # 4. Configured source charset hint (e.g. gbk / gb18030 / big5)
    if hint_charset:
        cand = _try_decode_prefer_clean(hint_charset)
        if cand is not None:
            return cand

    # 5. Strict GB18030 before statistical fallback
    try:
        return raw.decode("gb18030")
    except UnicodeDecodeError:
        pass

    best = charset_normalizer.from_bytes(raw).best()
    if best is not None:
        return str(best)
    if meta_enc_norm:
        return raw.decode(meta_enc_norm, errors="replace")
    return raw.decode("gb18030", errors="replace")


# ---------------------------------------------------------------------------
# Safe URL template & arithmetic expression parser (zero eval)
# ---------------------------------------------------------------------------

def _eval_safe_arithmetic(expr: str, variables: dict[str, int]) -> int:
    tree = ast.parse(expr.strip(), mode="eval")

    def _walk(node: ast.AST) -> int | float:
        if isinstance(node, ast.Expression):
            return _walk(node.body)
        if isinstance(node, ast.Constant) and type(node.value) in (int, float):
            val = node.value
            if abs(val) > 10**9:
                raise ValueError("算术常量超出范围")
            return val
        if isinstance(node, ast.Name):
            if node.id not in variables:
                raise ValueError(f"不允许的模板变量: {node.id}")
            return variables[node.id]
        if isinstance(node, ast.UnaryOp):
            operand = _walk(node.operand)
            if isinstance(node.op, ast.UAdd):
                return +operand
            if isinstance(node.op, ast.USub):
                return -operand
            raise ValueError("不支持的一元运算符")
        if isinstance(node, ast.BinOp):
            left = _walk(node.left)
            right = _walk(node.right)
            if isinstance(node.op, ast.Add):
                res = left + right
            elif isinstance(node.op, ast.Sub):
                res = left - right
            elif isinstance(node.op, ast.Mult):
                res = left * right
            elif isinstance(node.op, ast.FloorDiv):
                if right == 0:
                    raise ValueError("除数不能为零")
                res = left // right
            elif isinstance(node.op, ast.Div):
                if right == 0:
                    raise ValueError("除数不能为零")
                res = left / right
            elif isinstance(node.op, ast.Mod):
                if right == 0:
                    raise ValueError("取模除数不能为零")
                res = left % right
            else:
                raise ValueError("不支持的二元运算符")
            if abs(res) > 10**9:
                raise ValueError("算术结果超出范围")
            return res
        raise ValueError(f"不安全的模板语法节点: {type(node).__name__}")

    result = _walk(tree)
    return int(result)


def split_legado_url_and_options(raw_url: str) -> tuple[str, dict[str, Any]]:
    """Split Legado `url,{"method":"POST","body":"...","charset":"gbk"}` safely."""
    text = (raw_url or "").strip()
    if not text.endswith("}"):
        return text, {}

    # Walk backwards or scan top-level `,` followed by `{` (not `{{`) matching to end.
    in_quote: str | None = None
    escaped = False
    for idx, ch in enumerate(text):
        if escaped:
            escaped = False
            continue
        if in_quote is not None:
            if ch == "\\":
                escaped = True
            elif ch == in_quote:
                in_quote = None
            continue
        if ch in ("'", '"'):
            in_quote = ch
            continue
        if ch == ",":
            tail = text[idx + 1 :].lstrip()
            if tail.startswith("{") and not tail.startswith("{{"):
                parsed_opt = _parse_options_dict(tail)
                if parsed_opt is not None:
                    return text[:idx].strip(), parsed_opt
    return text, {}


def _parse_options_dict(raw_obj: str) -> dict[str, Any] | None:
    try:
        loaded = json.loads(raw_obj)
        if isinstance(loaded, dict):
            return loaded
    except json.JSONDecodeError:
        pass
    try:
        loaded = ast.literal_eval(raw_obj)
        if isinstance(loaded, dict):
            return loaded
    except (ValueError, SyntaxError):
        pass
    return None


_PAGE_BRANCH_RE = re.compile(r"<([^<>]*?),([^<>]*?)>")
_TEMPLATE_EXPR_RE = re.compile(r"\{\{([^{}]+)\}\}")


def render_url_template(
    template: str,
    *,
    keyword: str = "",
    page: int = 1,
    charset: str = "utf-8",
    raw_keyword: bool = False,
) -> str:
    """Interpolate `{{key}}`, `{{page}}`, `<page1,pageN>`, and safe arithmetic."""
    if not template:
        return ""
    page_num = max(1, int(page))
    enc = _query_encoding_name(charset)
    if raw_keyword:
        # JSON body value context: escape JSON string chars without surrounding quotes
        encoded_key = json.dumps(keyword, ensure_ascii=False)[1:-1]
    else:
        encoded_key = quote(keyword.encode(enc, errors="replace"), safe="")

    # Expand Legado `<first_page_part,subsequent_page_part>` paging branches first
    def _replace_branch(match: re.Match[str]) -> str:
        first_part, next_part = match.group(1), match.group(2)
        return first_part if page_num <= 1 else next_part

    expanded = _PAGE_BRANCH_RE.sub(_replace_branch, template)

    def _replace_token(match: re.Match[str]) -> str:
        inner = match.group(1).strip()
        if inner in ("key", "searchKey"):
            return encoded_key
        if inner == "page":
            return str(page_num)
        # Handle JS-like simple `encodeURI(key)` if any
        if inner in ("java.encodeURI(key)", "encodeURI(key)"):
            return quote(keyword.encode("utf-8", errors="replace"), safe="")
        return str(_eval_safe_arithmetic(inner, {"page": page_num}))

    return _TEMPLATE_EXPR_RE.sub(_replace_token, expanded)


# ---------------------------------------------------------------------------
# Lightweight tolerant HTML DOM tree
# ---------------------------------------------------------------------------

class _HtmlNode:
    __slots__ = ("tag", "attrs", "parent", "children", "order")

    def __init__(
        self,
        tag: str,
        attrs: dict[str, str] | None = None,
        parent: _HtmlNode | None = None,
        order: int = 0,
    ) -> None:
        self.tag = tag
        self.attrs: dict[str, str] = attrs if attrs is not None else {}
        self.parent = parent
        self.children: list[_HtmlNode | str] = []
        self.order = order

    @property
    def element_children(self) -> list[_HtmlNode]:
        return [c for c in self.children if isinstance(c, _HtmlNode)]

    @property
    def classes(self) -> list[str]:
        cls = self.attrs.get("class", "")
        return cls.split() if cls else []

    def append_text(self, text: str) -> None:
        if not text:
            return
        if self.children and isinstance(self.children[-1], str):
            self.children[-1] = self.children[-1] + text
        else:
            self.children.append(text)

    def own_text_nodes(self) -> list[str]:
        out: list[str] = []
        for child in self.children:
            if isinstance(child, str):
                cleaned = _clean_inline_ws(child)
                if cleaned:
                    out.append(cleaned)
        return out

    def own_text(self) -> str:
        return " ".join(self.own_text_nodes())

    def text(self, *, preserve_breaks: bool = False) -> str:
        parts: list[str] = []
        self._collect_text(parts, preserve_breaks=preserve_breaks)
        raw = "".join(parts)
        if preserve_breaks:
            lines = [_clean_inline_ws(line) for line in raw.splitlines()]
            return "\n".join(line for line in lines if line)
        return _clean_inline_ws(raw)

    def _collect_text(self, parts: list[str], *, preserve_breaks: bool) -> None:
        if self.tag in ("script", "style") and self.parent is not None:
            # When directly targeted (e.g. script#reader-data@text), caller invokes on self;
            # only skip script/style when recursing from ancestor containers!
            pass
        for child in self.children:
            if isinstance(child, str):
                parts.append(child)
            else:
                if child.tag in ("script", "style"):
                    continue
                if child.tag == "br":
                    parts.append("\n" if preserve_breaks else " ")
                    continue
                is_block = preserve_breaks and child.tag in _BLOCK_BREAK_TAGS
                if is_block:
                    parts.append("\n")
                child._collect_text(parts, preserve_breaks=preserve_breaks)
                if is_block:
                    parts.append("\n")

    def inner_html(self) -> str:
        return "".join(_serialize_html_child(c) for c in self.children)

    def outer_html(self) -> str:
        if self.tag == "#root":
            return self.inner_html()
        attr_str = "".join(
            f' {k}="{html.escape(v, quote=True)}"' for k, v in self.attrs.items()
        )
        if self.tag in _VOID_TAGS:
            return f"<{self.tag}{attr_str}>"
        return f"<{self.tag}{attr_str}>{self.inner_html()}</{self.tag}>"

    def iter_descendants(self) -> list[_HtmlNode]:
        result: list[_HtmlNode] = []
        stack: list[_HtmlNode] = list(reversed(self.element_children))
        while stack:
            node = stack.pop()
            result.append(node)
            el_kids = node.element_children
            if el_kids:
                stack.extend(reversed(el_kids))
        return result


def _serialize_html_child(child: _HtmlNode | str) -> str:
    if isinstance(child, str):
        return html.escape(child, quote=False)
    if child.tag in ("script", "style"):
        attr_str = "".join(
            f' {k}="{html.escape(v, quote=True)}"' for k, v in child.attrs.items()
        )
        raw_inner = "".join(c for c in child.children if isinstance(c, str))
        return f"<{child.tag}{attr_str}>{raw_inner}</{child.tag}>"
    return child.outer_html()


def _clean_inline_ws(value: str) -> str:
    if not value:
        return ""
    text = value.replace("\xa0", " ").replace("\u3000", " ")
    return re.sub(r"[ \t\r\f\v]+", " ", text).strip()


class _TolerantDomParser(HTMLParser):
    """Tolerant HTML5-like tree builder handling unclosed <dd>/<dt>/<li>/<p>/<td>/<tr>."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.root = _HtmlNode("#root", order=0)
        self._stack: list[_HtmlNode] = [self.root]
        self._node_count = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._node_count >= MAX_DOM_NODES:
            return
        lower = tag.lower()
        self._apply_implicit_autoclose(lower)

        parent = self._stack[-1]
        self._node_count += 1
        attr_dict: dict[str, str] = {}
        for k, v in attrs:
            if k:
                attr_dict[k.lower()] = html.unescape(v) if v is not None else ""

        node = _HtmlNode(lower, attr_dict, parent=parent, order=self._node_count)
        parent.children.append(node)
        if lower not in _VOID_TAGS and len(self._stack) < MAX_DOM_DEPTH:
            self._stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._node_count >= MAX_DOM_NODES:
            return
        lower = tag.lower()
        self._apply_implicit_autoclose(lower)
        parent = self._stack[-1]
        self._node_count += 1
        attr_dict = {
            k.lower(): (html.unescape(v) if v is not None else "")
            for k, v in attrs
            if k
        }
        node = _HtmlNode(lower, attr_dict, parent=parent, order=self._node_count)
        parent.children.append(node)

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if lower in _VOID_TAGS:
            return
        for idx in range(len(self._stack) - 1, 0, -1):
            if self._stack[idx].tag == lower:
                del self._stack[idx:]
                return

    def handle_data(self, data: str) -> None:
        if not data:
            return
        cur = self._stack[-1]
        cur.append_text(data)

    def handle_entityref(self, name: str) -> None:
        cur = self._stack[-1]
        if cur.tag in ("script", "style"):
            cur.append_text(f"&{name};")
        else:
            cur.append_text(html.unescape(f"&{name};"))

    def handle_charref(self, name: str) -> None:
        cur = self._stack[-1]
        if cur.tag in ("script", "style"):
            cur.append_text(f"&#{name};")
        else:
            cur.append_text(html.unescape(f"&#{name};"))

    def _apply_implicit_autoclose(self, incoming: str) -> None:
        if incoming in ("dd", "dt"):
            for idx in range(len(self._stack) - 1, 0, -1):
                t = self._stack[idx].tag
                if t in ("dd", "dt"):
                    del self._stack[idx:]
                    break
                if t in ("dl", "ul", "ol", "table", "div", "section"):
                    break
        elif incoming == "li":
            for idx in range(len(self._stack) - 1, 0, -1):
                t = self._stack[idx].tag
                if t == "li":
                    del self._stack[idx:]
                    break
                if t in ("ul", "ol", "menu", "div", "table"):
                    break
        elif incoming in ("td", "th"):
            for idx in range(len(self._stack) - 1, 0, -1):
                t = self._stack[idx].tag
                if t in ("td", "th"):
                    del self._stack[idx:]
                    break
                if t in ("tr", "table", "tbody", "thead", "tfoot"):
                    break
        elif incoming == "tr":
            for idx in range(len(self._stack) - 1, 0, -1):
                t = self._stack[idx].tag
                if t in ("td", "th", "tr"):
                    del self._stack[idx:]
                    if t == "tr":
                        break
                elif t in ("tbody", "thead", "tfoot", "table"):
                    break
        elif incoming in ("tbody", "thead", "tfoot"):
            for idx in range(len(self._stack) - 1, 0, -1):
                t = self._stack[idx].tag
                if t in ("td", "th", "tr", "tbody", "thead", "tfoot"):
                    del self._stack[idx:]
                elif t == "table":
                    break
        elif incoming == "option":
            if self._stack[-1].tag == "option":
                self._stack.pop()
        if incoming in _P_AUTOCLOSE_TRIGGERS:
            for idx in range(len(self._stack) - 1, 0, -1):
                t = self._stack[idx].tag
                if t == "p":
                    del self._stack[idx:]
                    break
                if t in ("div", "td", "th", "li", "dd", "article", "section"):
                    break


def parse_html_dom(raw_html: str) -> _HtmlNode:
    parser = _TolerantDomParser()
    parser.feed(raw_html or "")
    parser.close()
    return parser.root


# ---------------------------------------------------------------------------
# CSS Selector Engine
# ---------------------------------------------------------------------------

def _split_outside(text: str, sep: str) -> list[str]:
    """Split `text` by `sep` outside brackets `[]`, parens `()`, and quotes."""
    parts: list[str] = []
    buf: list[str] = []
    b_depth = 0
    p_depth = 0
    quote_ch: str | None = None
    escaped = False
    i = 0
    n = len(text)
    sep_len = len(sep)
    while i < n:
        ch = text[i]
        if escaped:
            buf.append(ch)
            escaped = False
            i += 1
            continue
        if ch == "\\":
            buf.append(ch)
            escaped = True
            i += 1
            continue
        if quote_ch is not None:
            buf.append(ch)
            if ch == quote_ch:
                quote_ch = None
            i += 1
            continue
        if ch in ("'", '"'):
            quote_ch = ch
            buf.append(ch)
            i += 1
            continue
        if ch == "[":
            b_depth += 1
            buf.append(ch)
            i += 1
            continue
        if ch == "]" and b_depth > 0:
            b_depth -= 1
            buf.append(ch)
            i += 1
            continue
        if ch == "(":
            p_depth += 1
            buf.append(ch)
            i += 1
            continue
        if ch == ")" and p_depth > 0:
            p_depth -= 1
            buf.append(ch)
            i += 1
            continue
        if b_depth == 0 and p_depth == 0 and text.startswith(sep, i):
            parts.append("".join(buf))
            buf.clear()
            i += sep_len
            continue
        buf.append(ch)
        i += 1
    parts.append("".join(buf))
    return parts


def _split_css_selector_and_attr(raw_css: str) -> tuple[str, str | None]:
    """Split `@css:<selector>@<attr>` at top-level trailing `@`."""
    body = raw_css[5:].strip() if raw_css.lower().startswith("@css:") else raw_css.strip()
    segments = _split_outside(body, "@")
    if len(segments) >= 2 and re.fullmatch(r"[A-Za-z][A-Za-z0-9_:-]*", segments[-1].strip()):
        return "@".join(segments[:-1]).strip(), segments[-1].strip()
    return body, None


def _tokenize_css_chain(selector: str) -> list[tuple[str, str]]:
    """Tokenize a single CSS selector into `[(combinator, compound_selector), ...]`."""
    steps: list[tuple[str, str]] = []
    comb = " "
    buf: list[str] = []
    b_depth = 0
    p_depth = 0
    quote_ch: str | None = None
    escaped = False

    i = 0
    s = selector.strip()
    n = len(s)
    while i < n:
        ch = s[i]
        if escaped:
            buf.append(ch)
            escaped = False
            i += 1
            continue
        if ch == "\\":
            buf.append(ch)
            escaped = True
            i += 1
            continue
        if quote_ch is not None:
            buf.append(ch)
            if ch == quote_ch:
                quote_ch = None
            i += 1
            continue
        if ch in ("'", '"'):
            quote_ch = ch
            buf.append(ch)
            i += 1
            continue
        if ch == "[":
            b_depth += 1
            buf.append(ch)
            i += 1
            continue
        if ch == "]" and b_depth > 0:
            b_depth -= 1
            buf.append(ch)
            i += 1
            continue
        if ch == "(":
            p_depth += 1
            buf.append(ch)
            i += 1
            continue
        if ch == ")" and p_depth > 0:
            p_depth -= 1
            buf.append(ch)
            i += 1
            continue

        if b_depth == 0 and p_depth == 0 and (ch in (">", "+", "~") or ch.isspace()):
            compound = "".join(buf).strip()
            if compound:
                steps.append((comb, compound))
                buf.clear()
                comb = " "
            # Absorb consecutive whitespace and any explicit combinator (`>`, `+`, `~`)
            next_comb = " "
            while i < n and (s[i].isspace() or s[i] in (">", "+", "~")):
                if s[i] in (">", "+", "~"):
                    next_comb = s[i]
                i += 1
            comb = next_comb
            continue

        buf.append(ch)
        i += 1

    tail = "".join(buf).strip()
    if tail:
        steps.append((comb, tail))
    return steps


@dataclass
class _CssCompound:
    tag: str | None = None
    el_id: str | None = None
    classes: list[str] = field(default_factory=list)
    attrs: list[tuple[str, str, str]] = field(default_factory=list)
    pseudos: list[tuple[str, str]] = field(default_factory=list)


_ATTR_EXPR_RE = re.compile(
    r"^\s*([A-Za-z0-9_:-]+)\s*(?:([~|^$*!]?=)\s*(.*?))?\s*$",
    re.DOTALL,
)


def _unquote(val: str) -> str:
    v = val.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
        return v[1:-1]
    return v


def _parse_css_compound(compound: str) -> _CssCompound:
    spec = _CssCompound()
    i = 0
    n = len(compound)

    # Optional leading tag or `*`
    if i < n and (compound[i] == "*" or compound[i].isalnum() or compound[i] in ("_", "-")):
        start = i
        while i < n and (compound[i].isalnum() or compound[i] in ("_", "-", "*")):
            i += 1
        tag = compound[start:i].lower()
        if tag != "*":
            spec.tag = tag

    while i < n:
        ch = compound[i]
        if ch == "#":
            i += 1
            start = i
            while i < n and compound[i] not in (".", "#", "[", ":"):
                i += 1
            spec.el_id = compound[start:i]
        elif ch == ".":
            i += 1
            start = i
            while i < n and compound[i] not in (".", "#", "[", ":"):
                i += 1
            if i > start:
                spec.classes.append(compound[start:i])
        elif ch == "[":
            i += 1
            start = i
            quote_ch: str | None = None
            while i < n:
                c = compound[i]
                if quote_ch is not None:
                    if c == quote_ch:
                        quote_ch = None
                elif c in ("'", '"'):
                    quote_ch = c
                elif c == "]":
                    break
                i += 1
            attr_body = compound[start:i]
            if i < n and compound[i] == "]":
                i += 1
            m = _ATTR_EXPR_RE.match(attr_body)
            if m:
                attr_name = m.group(1).lower()
                op = m.group(2) or ""
                attr_val = _unquote(m.group(3) or "") if op else ""
                spec.attrs.append((attr_name, op, attr_val))
        elif ch == ":":
            i += 1
            if i < n and compound[i] == ":":
                i += 1
            start = i
            while i < n and (compound[i].isalnum() or compound[i] == "-"):
                i += 1
            p_name = compound[start:i].lower()
            p_arg = ""
            if i < n and compound[i] == "(":
                i += 1
                arg_start = i
                depth = 1
                quote_ch = None
                while i < n and depth > 0:
                    c = compound[i]
                    if quote_ch is not None:
                        if c == quote_ch:
                            quote_ch = None
                    elif c in ("'", '"'):
                        quote_ch = c
                    elif c == "(":
                        depth += 1
                    elif c == ")":
                        depth -= 1
                        if depth == 0:
                            break
                    i += 1
                p_arg = compound[arg_start:i].strip()
                if i < n and compound[i] == ")":
                    i += 1
            spec.pseudos.append((p_name, p_arg))
        else:
            i += 1
    return spec


def _match_nth_formula(expr: str, pos_1based: int) -> bool:
    s = expr.strip().lower().replace(" ", "")
    if s == "odd":
        return pos_1based % 2 == 1
    if s == "even":
        return pos_1based % 2 == 0
    if re.fullmatch(r"[+-]?[0-9]+", s):
        return pos_1based == int(s)
    m = re.fullmatch(r"([+-]?[0-9]*)n([+-][0-9]+)?", s)
    if not m:
        return False
    a_raw, b_raw = m.group(1), m.group(2)
    if a_raw in ("", "+"):
        a = 1
    elif a_raw == "-":
        a = -1
    else:
        a = int(a_raw)
    b = int(b_raw) if b_raw else 0
    if a == 0:
        return pos_1based == b
    diff = pos_1based - b
    return (diff % a == 0) and (diff // a >= 0)


def _node_matches_compound(node: _HtmlNode, spec: _CssCompound) -> bool:
    if node.tag.startswith("#"):
        return False
    if spec.tag is not None and node.tag != spec.tag:
        return False
    if spec.el_id is not None and node.attrs.get("id", "") != spec.el_id:
        return False
    if spec.classes:
        node_classes = set(node.classes)
        for cls in spec.classes:
            if cls not in node_classes:
                return False
    for attr_name, op, target in spec.attrs:
        if attr_name not in node.attrs:
            if op == "!=":
                continue
            return False
        actual = node.attrs.get(attr_name, "")
        if op == "":
            continue
        elif op == "=":
            if actual != target:
                return False
        elif op == "!=":
            if actual == target:
                return False
        elif op == "^=":
            if not target or not actual.startswith(target):
                return False
        elif op == "$=":
            if not target or not actual.endswith(target):
                return False
        elif op == "*=":
            if not target or target not in actual:
                return False
        elif op == "~=":
            if not target or target not in actual.split():
                return False
        elif op == "|=":
            if actual != target and not actual.startswith(target + "-"):
                return False

    for p_name, p_arg in spec.pseudos:
        if p_name in ("eq", "gt", "lt"):
            # Collection-level Jsoup positional pseudo-classes are applied after candidate filtering
            continue
        if not _match_element_pseudo(node, p_name, p_arg):
            return False
    return True


def _match_element_pseudo(node: _HtmlNode, p_name: str, p_arg: str) -> bool:
    parent = node.parent
    siblings = parent.element_children if parent is not None else [node]
    if p_name == "first-child":
        return bool(siblings) and siblings[0] is node
    if p_name == "last-child":
        return bool(siblings) and siblings[-1] is node
    if p_name == "only-child":
        return len(siblings) == 1 and siblings[0] is node
    if p_name == "nth-child":
        idx = next((i + 1 for i, s in enumerate(siblings) if s is node), 0)
        return idx > 0 and _match_nth_formula(p_arg, idx)
    if p_name == "nth-last-child":
        idx = next((len(siblings) - i for i, s in enumerate(siblings) if s is node), 0)
        return idx > 0 and _match_nth_formula(p_arg, idx)
    if p_name in ("first-of-type", "last-of-type", "only-of-type", "nth-of-type", "nth-last-of-type"):
        same_type = [s for s in siblings if s.tag == node.tag]
        if p_name == "first-of-type":
            return bool(same_type) and same_type[0] is node
        if p_name == "last-of-type":
            return bool(same_type) and same_type[-1] is node
        if p_name == "only-of-type":
            return len(same_type) == 1 and same_type[0] is node
        if p_name == "nth-of-type":
            idx = next((i + 1 for i, s in enumerate(same_type) if s is node), 0)
            return idx > 0 and _match_nth_formula(p_arg, idx)
        idx = next((len(same_type) - i for i, s in enumerate(same_type) if s is node), 0)
        return idx > 0 and _match_nth_formula(p_arg, idx)
    if p_name == "not":
        matched = select_css([node], p_arg, match_self=True)
        return node not in matched
    if p_name == "has":
        return bool(select_css([node], p_arg, match_self=False))
    if p_name == "contains":
        needle = _unquote(p_arg)
        return needle.lower() in node.text().lower()
    if p_name == "containsown":
        needle = _unquote(p_arg)
        return needle.lower() in node.own_text().lower()
    if p_name in ("matches", "matchesown"):
        pattern = _unquote(p_arg)
        target_text = node.own_text() if p_name == "matchesown" else node.text()
        try:
            return re.search(pattern, target_text) is not None
        except re.error:
            return False
    if p_name == "empty":
        return not node.element_children and not node.own_text()
    return True


def _apply_collection_pseudos(nodes: list[_HtmlNode], spec: _CssCompound) -> list[_HtmlNode]:
    cur = nodes
    for p_name, p_arg in spec.pseudos:
        if p_name in ("eq", "gt", "lt") and re.fullmatch(r"[+-]?[0-9]+", p_arg.strip()):
            idx = int(p_arg.strip())
            if p_name == "eq":
                cur = [cur[idx]] if -len(cur) <= idx < len(cur) else []
            elif p_name == "gt":
                cur = cur[max(0, idx + 1) :]
            elif p_name == "lt":
                cur = cur[: max(0, idx)]
    return cur


def select_css(
    roots: list[_HtmlNode],
    selector: str,
    *,
    match_self: bool = False,
) -> list[_HtmlNode]:
    """Evaluate a CSS selector (including `,`, `>`, `+`, `~`, `:has`, `:not`, `:matchesOwn`)."""
    if not selector or not selector.strip():
        return []
    groups = _split_outside(selector, ",")
    collected: dict[int, _HtmlNode] = {}
    for group in groups:
        steps = _tokenize_css_chain(group)
        if not steps:
            continue
        cur = list(roots)
        for step_idx, (comb, compound_str) in enumerate(steps):
            spec = _parse_css_compound(compound_str)
            next_map: dict[int, _HtmlNode] = {}
            if step_idx == 0 and match_self and comb == " ":
                for node in cur:
                    if _node_matches_compound(node, spec):
                        next_map[node.order] = node
            elif comb == " ":
                for node in cur:
                    # Also allow matching the context root itself if it isn't `#root` and step_idx == 0?
                    # No: inside `bookList` item rules (e.g. `@css:a.wrap@href` on `<div class="item">`),
                    # descendants match `<a>`, and what if `bookList` item IS `<a class="wrap">` and
                    # sub-rule says `@css:a.wrap@href`? Check self ONLY if node.tag != "#root" and step_idx == 0
                    # when `not match_self` ONLY if descendants don't match or check self + descendants!
                    if step_idx == 0 and not node.tag.startswith("#") and _node_matches_compound(node, spec):
                        next_map[node.order] = node
                    for desc in node.iter_descendants():
                        if _node_matches_compound(desc, spec):
                            next_map[desc.order] = desc
            elif comb == ">":
                for node in cur:
                    for child in node.element_children:
                        if _node_matches_compound(child, spec):
                            next_map[child.order] = child
            elif comb == "+":
                for node in cur:
                    if node.parent is None:
                        continue
                    sibs = node.parent.element_children
                    for pos, sib in enumerate(sibs):
                        if sib is node and pos + 1 < len(sibs):
                            cand = sibs[pos + 1]
                            if _node_matches_compound(cand, spec):
                                next_map[cand.order] = cand
                            break
            elif comb == "~":
                for node in cur:
                    if node.parent is None:
                        continue
                    sibs = node.parent.element_children
                    seen = False
                    for sib in sibs:
                        if sib is node:
                            seen = True
                            continue
                        if seen and _node_matches_compound(sib, spec):
                            next_map[sib.order] = sib
            ordered_step = [next_map[k] for k in sorted(next_map)]
            cur = _apply_collection_pseudos(ordered_step, spec)
            if not cur:
                break
        for n_item in cur:
            collected[n_item.order] = n_item
    return [collected[k] for k in sorted(collected)]


# ---------------------------------------------------------------------------
# Classic Legado Jsoup Chain Engine (`class.foo@tag.a.0@text`, `[-1:0]`, `!0`)
# ---------------------------------------------------------------------------

_EXTRACTOR_NAMES: frozenset[str] = frozenset({
    "text", "textnodes", "owntext", "html", "all",
    "href", "src", "title", "content", "alt", "value",
    "data-original", "data-src", "data-lazy-src",
})
_INDEX_BRACKET_RE = re.compile(r"^(.*?)\[([0-9,\s:!+-]+)\]$")
_BANG_EXCLUDE_RE = re.compile(r"^(.*?)!([0-9:+-]+)$")
_DOT_INDEX_RE = re.compile(r"^(.*?)\.([+-]?[0-9]+)$")


def _extract_attr_from_node(node: _HtmlNode, attr_spec: str, *, preserve_breaks: bool = False) -> str:
    low = attr_spec.strip().lower()
    if low == "text":
        if node.tag in ("script", "style"):
            return "".join(c for c in node.children if isinstance(c, str)).strip()
        return node.text(preserve_breaks=preserve_breaks)
    if low == "textnodes":
        return "\n".join(node.own_text_nodes())
    if low == "owntext":
        return node.own_text()
    if low == "html":
        return node.inner_html()
    if low == "all":
        return node.outer_html()
    return node.attrs.get(low, "")


def _apply_legado_index_expr(items: list[_HtmlNode], expr: str) -> list[_HtmlNode]:
    """Apply Legado `[start:end(:step)]`, `[i,j]`, or `[!0,-1]` index rule."""
    n = len(items)
    if n == 0:
        return []
    raw = expr.strip()
    if not raw:
        return items
    exclude = raw.startswith("!")
    if exclude:
        raw = raw[1:].strip()

    picked_indices: list[int] = []
    for part in raw.split(","):
        tok = part.strip()
        if not tok:
            continue
        if tok.startswith("!"):
            tok = tok[1:].strip()
            exclude = True
        if ":" in tok:
            segs = [s.strip() for s in tok.split(":")]
            start = int(segs[0]) if segs[0] else 0
            end = int(segs[1]) if len(segs) > 1 and segs[1] else (n - 1)
            if start < 0:
                start += n
            if end < 0:
                end += n
            start = max(0, min(n - 1, start))
            end = max(0, min(n - 1, end))
            step_mag = abs(int(segs[2])) if len(segs) > 2 and segs[2] else 1
            step_mag = max(1, step_mag)
            if start <= end:
                picked_indices.extend(range(start, end + 1, step_mag))
            else:
                picked_indices.extend(range(start, end - 1, -step_mag))
        else:
            idx = int(tok)
            if idx < 0:
                idx += n
            if 0 <= idx < n:
                picked_indices.append(idx)

    if exclude:
        excluded = set(picked_indices)
        return [item for idx, item in enumerate(items) if idx not in excluded]
    return [items[idx] for idx in picked_indices if 0 <= idx < n]


def _eval_jsoup_step_nodes(roots: list[_HtmlNode], raw_step: str) -> list[_HtmlNode]:
    step = raw_step.strip()
    if not step:
        return roots

    # Extract optional trailing `[idx]`, `!idx`, or `.idx`
    bracket_expr: str | None = None
    bang_expr: str | None = None
    dot_idx: int | None = None

    m_br = _INDEX_BRACKET_RE.match(step)
    if m_br:
        step = m_br.group(1).strip()
        bracket_expr = m_br.group(2)
    else:
        m_bang = _BANG_EXCLUDE_RE.match(step)
        if m_bang:
            step = m_bang.group(1).strip()
            bang_expr = m_bang.group(2)
        else:
            m_dot = _DOT_INDEX_RE.match(step)
            if m_dot and m_dot.group(1):
                prefix_cand = m_dot.group(1)
                # Ensure `class.foo.0` -> prefix `class.foo`, idx `0`, while `class.0` keeps class name `0`
                if (
                    prefix_cand.startswith(("class.", "id.", "tag.", "text."))
                    or prefix_cand == "children"
                    or "." not in prefix_cand
                ):
                    step = prefix_cand
                    dot_idx = int(m_dot.group(2))

    matched_map: dict[int, _HtmlNode] = {}
    if step == "children" or step == "":
        ordered: list[_HtmlNode] = []
        for r in roots:
            if step == "children":
                for c in r.element_children:
                    if c.order not in matched_map:
                        matched_map[c.order] = c
                        ordered.append(c)
            else:
                ordered.append(r)
    elif step.startswith("class."):
        wanted = step[6:].strip().split()
        ordered = []
        for r in roots:
            candidates = ([r] if not r.tag.startswith("#") else []) + r.iter_descendants()
            for el in candidates:
                el_cls = set(el.classes)
                if wanted and all(w in el_cls for w in wanted) and el.order not in matched_map:
                    matched_map[el.order] = el
                    ordered.append(el)
    elif step.startswith("id."):
        wanted_id = step[3:].strip()
        ordered = []
        for r in roots:
            candidates = ([r] if not r.tag.startswith("#") else []) + r.iter_descendants()
            for el in candidates:
                if el.attrs.get("id") == wanted_id and el.order not in matched_map:
                    matched_map[el.order] = el
                    ordered.append(el)
    elif step.startswith("tag."):
        wanted_tag = step[4:].strip().lower()
        ordered = []
        for r in roots:
            # In Jsoup/Legado `tag.a` searches descendants (and self if matching)
            candidates = ([r] if not r.tag.startswith("#") else []) + r.iter_descendants()
            for el in candidates:
                if (wanted_tag == "*" or el.tag == wanted_tag) and el.order not in matched_map:
                    matched_map[el.order] = el
                    ordered.append(el)
    elif step.startswith("text."):
        needle = step[5:].strip()
        ordered = []
        for r in roots:
            for el in r.iter_descendants():
                # Match innermost/leaf or explicit link elements containing `needle`
                if needle and needle in el.text() and el.order not in matched_map:
                    if el.tag == "a" or needle in el.own_text() or not el.element_children:
                        matched_map[el.order] = el
                        ordered.append(el)
    else:
        ordered = select_css(roots, step)

    if dot_idx is not None:
        idx = dot_idx + len(ordered) if dot_idx < 0 else dot_idx
        return [ordered[idx]] if 0 <= idx < len(ordered) else []
    if bang_expr is not None:
        ex_indices: set[int] = set()
        for tok in bang_expr.split(":"):
            if tok and re.fullmatch(r"[+-]?[0-9]+", tok):
                val = int(tok)
                if val < 0:
                    val += len(ordered)
                ex_indices.add(val)
        return [el for i, el in enumerate(ordered) if i not in ex_indices]
    if bracket_expr is not None:
        return _apply_legado_index_expr(ordered, bracket_expr)
    return ordered


def eval_jsoup_chain_nodes(roots: list[_HtmlNode], rule: str) -> tuple[list[_HtmlNode], str | None]:
    steps = [s.strip() for s in _split_outside(rule.strip(), "@") if s.strip()]
    if not steps:
        return [], None

    # Single bare extractor like `"text"` or `"href"` on current node
    if len(steps) == 1 and steps[0].lower() in _EXTRACTOR_NAMES:
        return list(roots), steps[0]

    extractor: str | None = None
    if len(steps) >= 2:
        last = steps[-1]
        last_low = last.lower()
        if (
            last_low in _EXTRACTOR_NAMES
            or (
                re.fullmatch(r"[A-Za-z][A-Za-z0-9_:-]*", last)
                and not last_low.startswith(("class.", "id.", "tag.", "text.", "children"))
                and last_low != "children"
            )
        ):
            extractor = last
            steps = steps[:-1]

    cur = list(roots)
    for st in steps:
        cur = _eval_jsoup_step_nodes(cur, st)
        if not cur:
            break
    return cur, extractor


# ---------------------------------------------------------------------------
# XPath Evaluator (pure stdlib over _HtmlNode)
# ---------------------------------------------------------------------------

def _split_xpath_steps(xpath: str) -> list[tuple[str, str]]:
    """Parse XPath into `[(axis_op, step_expr), ...]` where axis_op is `'/'` or `'//'`."""
    s = xpath.strip()
    steps: list[tuple[str, str]] = []
    i = 0
    n = len(s)

    if s.startswith(".//"):
        axis = ".//"
        i = 3
    elif s.startswith("./"):
        axis = "./"
        i = 2
    elif s.startswith("//"):
        axis = "//"
        i = 2
    elif s.startswith("/"):
        axis = "/"
        i = 1
    else:
        axis = "./"

    buf: list[str] = []
    b_depth = 0
    p_depth = 0
    quote_ch: str | None = None
    while i < n:
        ch = s[i]
        if quote_ch is not None:
            buf.append(ch)
            if ch == quote_ch:
                quote_ch = None
            i += 1
            continue
        if ch in ("'", '"'):
            quote_ch = ch
            buf.append(ch)
            i += 1
            continue
        if ch == "[":
            b_depth += 1
            buf.append(ch)
            i += 1
            continue
        if ch == "]" and b_depth > 0:
            b_depth -= 1
            buf.append(ch)
            i += 1
            continue
        if ch == "(":
            p_depth += 1
            buf.append(ch)
            i += 1
            continue
        if ch == ")" and p_depth > 0:
            p_depth -= 1
            buf.append(ch)
            i += 1
            continue
        if b_depth == 0 and p_depth == 0 and ch == "/":
            step_body = "".join(buf).strip()
            if step_body:
                steps.append((axis, step_body))
                buf.clear()
            if i + 1 < n and s[i + 1] == "/":
                axis = "//"
                i += 2
            else:
                axis = "/"
                i += 1
            continue
        buf.append(ch)
        i += 1

    tail = "".join(buf).strip()
    if tail:
        steps.append((axis, tail))
    return steps


def _parse_xpath_step(step_expr: str) -> tuple[str, list[str]]:
    i = 0
    n = len(step_expr)
    while i < n and step_expr[i] != "[":
        i += 1
    name = step_expr[:i].strip()
    preds: list[str] = []
    while i < n:
        if step_expr[i] == "[":
            i += 1
            start = i
            depth = 1
            quote_ch: str | None = None
            while i < n and depth > 0:
                c = step_expr[i]
                if quote_ch is not None:
                    if c == quote_ch:
                        quote_ch = None
                elif c in ("'", '"'):
                    quote_ch = c
                elif c == "[":
                    depth += 1
                elif c == "]":
                    depth -= 1
                    if depth == 0:
                        break
                i += 1
            preds.append(step_expr[start:i].strip())
            if i < n and step_expr[i] == "]":
                i += 1
        else:
            i += 1
    return name, preds


def _eval_xpath_value(node: _HtmlNode, token: str) -> str:
    t = token.strip()
    if t in ("text()", "."):
        return node.text()
    if t.startswith("@"):
        return node.attrs.get(t[1:].strip().lower(), "")
    if (len(t) >= 2 and t[0] == t[-1] and t[0] in ("'", '"')):
        return t[1:-1]
    return t


def _match_xpath_predicate(node: _HtmlNode, pred: str, pos_1based: int, total: int) -> bool:
    p = pred.strip()
    if not p:
        return True
    # Boolean ` or ` / ` and ` outside quotes/parens
    or_parts = _split_outside(p, " or ")
    if len(or_parts) > 1:
        return any(_match_xpath_predicate(node, sub, pos_1based, total) for sub in or_parts)
    and_parts = _split_outside(p, " and ")
    if len(and_parts) > 1:
        return all(_match_xpath_predicate(node, sub, pos_1based, total) for sub in and_parts)

    if p.startswith("not(") and p.endswith(")"):
        return not _match_xpath_predicate(node, p[4:-1], pos_1based, total)

    if re.fullmatch(r"[0-9]+", p):
        return pos_1based == int(p)
    if p == "last()":
        return pos_1based == total
    m_last = re.fullmatch(r"last\(\)\s*-\s*([0-9]+)", p)
    if m_last:
        return pos_1based == total - int(m_last.group(1))

    m_pos = re.fullmatch(r"position\(\)\s*(=|!=|<=|>=|<|>)\s*([0-9]+)", p)
    if m_pos:
        op, rhs = m_pos.group(1), int(m_pos.group(2))
        return _compare_num(pos_1based, op, rhs)

    m_func = re.fullmatch(r"(contains|starts-with)\(\s*([^,]+?)\s*,\s*(.+)\s*\)", p)
    if m_func:
        fn, arg1, arg2 = m_func.group(1), m_func.group(2), _unquote(m_func.group(3))
        lhs_val = _eval_xpath_value(node, arg1)
        return (arg2 in lhs_val) if fn == "contains" else lhs_val.startswith(arg2)

    for op in ("!=", "="):
        parts = _split_outside(p, op)
        if len(parts) == 2:
            lhs = parts[0].strip()
            rhs = _unquote(parts[1].strip())
            if lhs.startswith("@"):
                attr_key = lhs[1:].strip().lower()
                if attr_key not in node.attrs:
                    return op == "!="
                actual = node.attrs.get(attr_key, "")
            else:
                actual = _eval_xpath_value(node, lhs)
            return (actual == rhs) if op == "=" else (actual != rhs)

    if p.startswith("@"):
        return p[1:].strip().lower() in node.attrs

    # Child tag existence predicate e.g. `div[a]`
    tag_check = p.lower()
    return any(c.tag == tag_check for c in node.element_children)


def _compare_num(lhs: float, op: str, rhs: float) -> bool:
    if op in ("=", "=="):
        return lhs == rhs
    if op == "!=":
        return lhs != rhs
    if op == "<":
        return lhs < rhs
    if op == "<=":
        return lhs <= rhs
    if op == ">":
        return lhs > rhs
    if op == ">=":
        return lhs >= rhs
    return False


def eval_xpath(
    roots: list[_HtmlNode],
    raw_xpath: str,
    *,
    doc_root: _HtmlNode | None = None,
    preserve_breaks: bool = False,
) -> tuple[list[_HtmlNode], list[str] | None]:
    """Evaluate XPath, returning `(matched_nodes, extracted_strings_or_None)`."""
    xp = raw_xpath[7:].strip() if raw_xpath.lower().startswith("@xpath:") else raw_xpath.strip()
    unions = _split_outside(xp, "|")
    if len(unions) > 1:
        all_nodes: dict[int, _HtmlNode] = {}
        all_strs: list[str] = []
        has_str = False
        for u in unions:
            u_nodes, u_strs = eval_xpath(roots, u, doc_root=doc_root, preserve_breaks=preserve_breaks)
            for n_item in u_nodes:
                all_nodes[n_item.order] = n_item
            if u_strs is not None:
                has_str = True
                all_strs.extend(u_strs)
        return [all_nodes[k] for k in sorted(all_nodes)], (all_strs if has_str else None)

    steps = _split_xpath_steps(xp)
    if not steps:
        return [], None

    cur: list[_HtmlNode] = list(roots)
    for idx, (axis, step_expr) in enumerate(steps):
        name, preds = _parse_xpath_step(step_expr)
        low_name = name.lower()

        # Terminal string extractors: `@attr` or `text()`
        if name.startswith("@"):
            attr_key = name[1:].strip().lower()
            targets = cur if axis in ("/", "./") else _collect_self_and_descendants(cur)
            vals = [el.attrs[attr_key] for el in targets if attr_key in el.attrs]
            return [], vals
        if low_name == "text()":
            vals = []
            if axis in ("//", ".//"):
                for el in cur:
                    t = el.text(preserve_breaks=preserve_breaks)
                    if t:
                        vals.append(t)
            else:
                for el in cur:
                    vals.extend(el.own_text_nodes())
            return [], vals

        if idx == 0 and axis in ("/", "//") and doc_root is not None:
            seed = [doc_root]
        else:
            seed = cur

        if name == ".":
            next_nodes = list(seed)
        elif name == "..":
            seen_p: dict[int, _HtmlNode] = {}
            for el in seed:
                if el.parent is not None:
                    seen_p[el.parent.order] = el.parent
            next_nodes = [seen_p[k] for k in sorted(seen_p)]
        else:
            next_map: dict[int, _HtmlNode] = {}
            for el in seed:
                if axis in ("//", ".//"):
                    pool = ([el] if not el.tag.startswith("#") and axis == "//" else []) + el.iter_descendants()
                else:
                    pool = el.element_children
                candidates = [
                    c for c in pool if (low_name in ("*", "node()") or c.tag == low_name)
                ]
                for pred in preds:
                    total = len(candidates)
                    candidates = [
                        c
                        for pos, c in enumerate(candidates, start=1)
                        if _match_xpath_predicate(c, pred, pos, total)
                    ]
                for c in candidates:
                    next_map[c.order] = c
            next_nodes = [next_map[k] for k in sorted(next_map)]

        cur = next_nodes
        if not cur:
            break
    return cur, None


def _collect_self_and_descendants(nodes: list[_HtmlNode]) -> list[_HtmlNode]:
    seen: dict[int, _HtmlNode] = {}
    for n_item in nodes:
        if not n_item.tag.startswith("#"):
            seen[n_item.order] = n_item
        for d in n_item.iter_descendants():
            seen[d.order] = d
    return [seen[k] for k in sorted(seen)]


# ---------------------------------------------------------------------------
# JSONPath & `{$.id}` Template Evaluator
# ---------------------------------------------------------------------------

_JSON_FILTER_RE = re.compile(
    r"^\?\(\s*@\.([A-Za-z0-9_.-]+)\s*(?:(==|!=|>=|<=|>|<|=~)\s*(.+?))?\s*\)$"
)
_JSON_TEMPLATE_RE = re.compile(r"\{\{\s*(\$\.[^{}]+?)\s*\}\}|\{\s*(\$\.[^{}]+?)\s*\}")


def _parse_json_literal(raw: str) -> Any:
    s = raw.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        return s[1:-1]
    if s == "true":
        return True
    if s == "false":
        return False
    if s in ("null", "None"):
        return None
    if re.fullmatch(r"[+-]?[0-9]+", s):
        return int(s)
    if re.fullmatch(r"[+-]?[0-9]+\.[0-9]+", s):
        return float(s)
    return s


def _json_values_match(actual: Any, op: str, expected: Any) -> bool:
    if op == "=~":
        try:
            return re.search(str(expected), "" if actual is None else str(actual)) is not None
        except re.error:
            return False

    # Coerce int <-> numeric string cleanly (excluding bool!) for APIs returning 0 vs "0"
    lhs, rhs = actual, expected
    if type(lhs) is not bool and type(rhs) is not bool:
        if isinstance(lhs, (int, float)) and isinstance(rhs, str) and re.fullmatch(r"[+-]?[0-9]+(?:\.[0-9]+)?", rhs):
            rhs = float(rhs) if "." in rhs else int(rhs)
        elif isinstance(rhs, (int, float)) and isinstance(lhs, str) and re.fullmatch(r"[+-]?[0-9]+(?:\.[0-9]+)?", lhs):
            lhs = float(lhs) if "." in lhs else int(lhs)

    if op == "==":
        return lhs == rhs
    if op == "!=":
        return lhs != rhs
    try:
        if op == ">":
            return lhs > rhs
        if op == ">=":
            return lhs >= rhs
        if op == "<":
            return lhs < rhs
        if op == "<=":
            return lhs <= rhs
    except TypeError:
        return False
    return False


def _resolve_dotted_field(obj: Any, dotted: str) -> Any:
    cur = obj
    for part in dotted.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return None
    return cur


def _recursive_find_key(obj: Any, key: str, out: list[Any]) -> None:
    if isinstance(obj, dict):
        if key in obj:
            out.append(obj[key])
        for v in obj.values():
            _recursive_find_key(v, key, out)
    elif isinstance(obj, list):
        for item in obj:
            _recursive_find_key(item, key, out)


def eval_jsonpath(data: Any, raw_path: str) -> list[Any]:
    """Evaluate JSONPath (`$.a.b[*]`, `$..key`, `$.arr[0]`, `[?(@.genre == '0')]`)."""
    path = raw_path[6:].strip() if raw_path.lower().startswith("@json:") else raw_path.strip()
    if path == "$":
        return [data]
    if path.startswith("$"):
        path = path[1:]

    cur: list[Any] = [data]
    i = 0
    n = len(path)
    while i < n and cur:
        if path.startswith("..", i):
            i += 2
            start = i
            while i < n and path[i] not in (".", "["):
                i += 1
            key = path[start:i].strip()
            if not key:
                continue
            found: list[Any] = []
            for item in cur:
                if key == "*":
                    if isinstance(item, dict):
                        found.extend(item.values())
                    elif isinstance(item, list):
                        found.extend(item)
                else:
                    _recursive_find_key(item, key, found)
            cur = found
        elif path[i] == ".":
            i += 1
            start = i
            while i < n and path[i] not in (".", "["):
                i += 1
            key = path[start:i].strip()
            if not key:
                continue
            next_items: list[Any] = []
            for item in cur:
                if key == "*":
                    if isinstance(item, dict):
                        next_items.extend(item.values())
                    elif isinstance(item, list):
                        next_items.extend(item)
                elif isinstance(item, dict) and key in item:
                    next_items.append(item[key])
            cur = next_items
        elif path[i] == "[":
            i += 1
            start = i
            depth = 1
            quote_ch: str | None = None
            while i < n and depth > 0:
                c = path[i]
                if quote_ch is not None:
                    if c == quote_ch:
                        quote_ch = None
                elif c in ("'", '"'):
                    quote_ch = c
                elif c == "[":
                    depth += 1
                elif c == "]":
                    depth -= 1
                    if depth == 0:
                        break
                i += 1
            inner = path[start:i].strip()
            if i < n and path[i] == "]":
                i += 1

            next_items = []
            if inner == "*":
                for item in cur:
                    if isinstance(item, list):
                        next_items.extend(item)
                    elif isinstance(item, dict):
                        next_items.extend(item.values())
            elif inner.startswith("?("):
                m_flt = _JSON_FILTER_RE.match(inner)
                if m_flt:
                    field_path = m_flt.group(1)
                    op = m_flt.group(2)
                    rhs_raw = m_flt.group(3)
                    expected = _parse_json_literal(rhs_raw) if op and rhs_raw is not None else None
                    for item in cur:
                        candidates = item if isinstance(item, list) else ([item] if isinstance(item, dict) else [])
                        for cand in candidates:
                            if not isinstance(cand, dict):
                                continue
                            val = _resolve_dotted_field(cand, field_path)
                            if op is None:
                                if val:
                                    next_items.append(cand)
                            elif _json_values_match(val, op, expected):
                                next_items.append(cand)
            elif (len(inner) >= 2 and inner[0] == inner[-1] and inner[0] in ("'", '"')):
                k_name = inner[1:-1]
                for item in cur:
                    if isinstance(item, dict) and k_name in item:
                        next_items.append(item[k_name])
            elif ":" in inner:
                segs = [s.strip() for s in inner.split(":")]
                s_idx = int(segs[0]) if segs[0] else None
                e_idx = int(segs[1]) if len(segs) > 1 and segs[1] else None
                step = int(segs[2]) if len(segs) > 2 and segs[2] else None
                for item in cur:
                    if isinstance(item, list):
                        next_items.extend(item[slice(s_idx, e_idx, step)])
            elif re.fullmatch(r"[+-]?[0-9]+", inner):
                idx = int(inner)
                for item in cur:
                    if isinstance(item, list) and -len(item) <= idx < len(item):
                        next_items.append(item[idx])
            cur = next_items
        else:
            start = i
            while i < n and path[i] not in (".", "["):
                i += 1
            key = path[start:i].strip()
            if key:
                cur = [item[key] for item in cur if isinstance(item, dict) and key in item]
    return cur


def _json_val_to_str(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, (str, int, float, bool)):
        return str(val)
    return json.dumps(val, ensure_ascii=False)


# ---------------------------------------------------------------------------
# Unified Declarative Rule Dispatcher (`||`, `&&`, `%%`, `##regex##replace`)
# ---------------------------------------------------------------------------

def _strip_untrusted_js(rule: str) -> str:
    """Strip any `<js>...</js>`, `@js:...`, or `javascript:` segments — never execute untrusted JS."""
    if not rule:
        return ""
    cleaned = _JS_BLOCK_RE.sub("", rule).strip()
    m_at = _AT_JS_RE.search(cleaned)
    if m_at is not None:
        cleaned = cleaned[: m_at.start()].strip()
    if _SCRIPT_SCHEME_RE.match(cleaned):
        return ""
    return cleaned


def _split_regex_suffix(rule: str) -> tuple[str, str | None, str, bool]:
    """Split `selector##pattern##replacement` (and trailing `###` first-only flag)."""
    if "##" not in rule:
        return rule, None, "", False
    parts = rule.split("##", 3)
    selector = parts[0]
    pattern = parts[1] if len(parts) > 1 else None
    if len(parts) == 2:
        return selector, pattern, "", False
    if len(parts) == 3:
        return selector, pattern, parts[2], False
    # 4 parts (`sel##pat##rep###` or `sel##pat##rep##...`)
    return selector, pattern, parts[2], True


def _java_repl_to_python(repl: str) -> str:
    out: list[str] = []
    i = 0
    n = len(repl)
    while i < n:
        ch = repl[i]
        if ch == "\\" and i + 1 < n and repl[i + 1] == "$":
            out.append("$")
            i += 2
            continue
        if ch == "$" and i + 1 < n and repl[i + 1].isdigit():
            j = i + 1
            while j < n and repl[j].isdigit():
                j += 1
            out.append(f"\\g<{repl[i + 1 : j]}>")
            i = j
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def apply_legado_regex(value: str, pattern: str | None, replacement: str, only_first: bool = False) -> str:
    if not value or not pattern:
        return value
    py_repl = _java_repl_to_python(replacement)
    try:
        if only_first:
            m = re.search(pattern, value)
            if not m:
                return ""
            return m.expand(py_repl) if replacement else m.group(0)
        return re.sub(pattern, py_repl, value)
    except re.error:
        return value


def _try_parse_json(raw_text: str) -> Any | None:
    stripped = (raw_text or "").strip()
    if not stripped or stripped[0] not in ("{", "["):
        return None
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        return None


def _is_xpath_rule(rule: str) -> bool:
    r = rule.strip()
    return r.lower().startswith("@xpath:") or r.startswith(("//", "./", ".//", "(/"))


def _is_json_rule(rule: str) -> bool:
    r = rule.strip()
    return r.lower().startswith("@json:") or r.startswith(("$.", "$[", "$..")) or r == "$"


def evaluate_list_rule(
    context: _HtmlNode | dict[str, Any] | list[Any] | str,
    raw_rule: str,
    *,
    doc_root: _HtmlNode | None = None,
) -> list[Any]:
    """Evaluate a list-producing rule (`bookList` / `chapterList`)."""
    rule = _strip_untrusted_js(raw_rule)
    if not rule:
        return []

    reverse_list = False
    if rule.startswith("-") and not rule.startswith("-1"):
        reverse_list = True
        rule = rule[1:].strip()

    selector_part, _, _, _ = _split_regex_suffix(rule)

    # Top-level `||` fallback
    or_branches = _split_outside(selector_part, "||")
    if len(or_branches) > 1:
        for branch in or_branches:
            res = evaluate_list_rule(context, branch, doc_root=doc_root)
            if res:
                return list(reversed(res)) if reverse_list else res
        return []

    # Top-level `&&` concatenation
    and_branches = _split_outside(selector_part, "&&")
    if len(and_branches) > 1:
        combined: list[Any] = []
        for branch in and_branches:
            combined.extend(evaluate_list_rule(context, branch, doc_root=doc_root))
        return list(reversed(combined)) if reverse_list else combined

    # Top-level `%%` interleave
    zip_branches = _split_outside(selector_part, "%%")
    if len(zip_branches) > 1:
        lists = [evaluate_list_rule(context, b, doc_root=doc_root) for b in zip_branches]
        max_len = max((len(lst) for lst in lists), default=0)
        interleaved: list[Any] = []
        for idx in range(max_len):
            for lst in lists:
                if idx < len(lst):
                    interleaved.append(lst[idx])
        return list(reversed(interleaved)) if reverse_list else interleaved

    items = _eval_single_list_rule(context, selector_part.strip(), doc_root=doc_root)
    if reverse_list:
        items = list(reversed(items))
    return items


def _eval_single_list_rule(
    context: _HtmlNode | dict[str, Any] | list[Any] | str,
    rule: str,
    *,
    doc_root: _HtmlNode | None = None,
) -> list[Any]:
    if not rule:
        return []

    if _is_json_rule(rule) or isinstance(context, (dict, list)):
        json_ctx = _try_parse_json(context) if isinstance(context, str) else context
        if isinstance(json_ctx, _HtmlNode):
            json_ctx = _try_parse_json(json_ctx.text())
        if json_ctx is None:
            return []
        j_path = rule if _is_json_rule(rule) else f"$.{rule}"
        vals = eval_jsonpath(json_ctx, j_path)
        # If a single array was returned (e.g. `$.data` where `data` is `[...]`), unpack it!
        if len(vals) == 1 and isinstance(vals[0], list):
            return vals[0]
        return vals

    dom_node = parse_html_dom(context) if isinstance(context, str) else context
    root_ref = doc_root or dom_node

    if _is_xpath_rule(rule):
        nodes, strs = eval_xpath([dom_node], rule, doc_root=root_ref)
        return strs if strs is not None else nodes

    if rule.lower().startswith("@css:"):
        sel, attr = _split_css_selector_and_attr(rule)
        nodes = ([dom_node] if attr else []) if not sel.strip() else select_css([dom_node], sel)
        if attr:
            return [_extract_attr_from_node(n_item, attr) for n_item in nodes]
        return nodes

    nodes, attr = eval_jsoup_chain_nodes([dom_node], rule)
    if attr:
        return [_extract_attr_from_node(n_item, attr) for n_item in nodes]
    return nodes


def evaluate_string_rule(
    context: _HtmlNode | dict[str, Any] | list[Any] | str,
    raw_rule: str,
    *,
    base_url: str = "",
    is_url: bool = False,
    preserve_breaks: bool = False,
    doc_root: _HtmlNode | None = None,
) -> str:
    """Evaluate a string/URL-producing Legado rule on an HTML node, JSON dict, or text."""
    all_vals = evaluate_string_list(
        context,
        raw_rule,
        base_url=base_url,
        is_url=is_url,
        preserve_breaks=preserve_breaks,
        doc_root=doc_root,
    )
    if not all_vals:
        return ""
    if is_url:
        return all_vals[0]
    joiner = "\n" if preserve_breaks else (" " if len(all_vals) > 1 else "")
    if preserve_breaks:
        return "\n".join(v for v in all_vals if v)
    return joiner.join(v for v in all_vals if v).strip()


def evaluate_string_list(
    context: _HtmlNode | dict[str, Any] | list[Any] | str,
    raw_rule: str,
    *,
    base_url: str = "",
    is_url: bool = False,
    preserve_breaks: bool = False,
    doc_root: _HtmlNode | None = None,
) -> list[str]:
    """Evaluate a rule into a list of extracted strings (useful for content & multi-URL TOC)."""
    rule = _strip_untrusted_js(raw_rule)
    if not rule:
        return []

    selector_part, rx_pat, rx_repl, rx_first = _split_regex_suffix(rule)

    or_branches = _split_outside(selector_part, "||")
    if len(or_branches) > 1:
        for branch in or_branches:
            vals = evaluate_string_list(
                context,
                branch,
                base_url="",
                is_url=False,
                preserve_breaks=preserve_breaks,
                doc_root=doc_root,
            )
            vals = _postprocess_strings(vals, rx_pat, rx_repl, rx_first, base_url, is_url)
            if vals:
                return vals
        return []

    and_branches = _split_outside(selector_part, "&&")
    if len(and_branches) > 1:
        combined: list[str] = []
        for branch in and_branches:
            combined.extend(
                evaluate_string_list(
                    context,
                    branch,
                    base_url="",
                    is_url=False,
                    preserve_breaks=preserve_breaks,
                    doc_root=doc_root,
                )
            )
        return _postprocess_strings(combined, rx_pat, rx_repl, rx_first, base_url, is_url)

    raw_vals = _eval_single_string_list(
        context,
        selector_part.strip(),
        preserve_breaks=preserve_breaks,
        doc_root=doc_root,
    )
    return _postprocess_strings(raw_vals, rx_pat, rx_repl, rx_first, base_url, is_url)


def _postprocess_strings(
    values: list[str],
    rx_pat: str | None,
    rx_repl: str,
    rx_first: bool,
    base_url: str,
    is_url: bool,
) -> list[str]:
    out: list[str] = []
    for v in values:
        cur = v.strip() if not rx_pat else v
        if rx_pat:
            cur = apply_legado_regex(cur, rx_pat, rx_repl, only_first=rx_first)
        cur = cur.strip()
        if not cur:
            continue
        if is_url:
            if cur.lower().startswith(("javascript:", "mailto:", "tel:", "data:", "about:")):
                continue
            if base_url:
                cur = _urljoin_preserving_options(base_url, cur)
        out.append(cur)
    return out


def _urljoin_preserving_options(base_url: str, raw_target: str) -> str:
    url_part, opts = split_legado_url_and_options(raw_target)
    joined = urljoin(base_url, url_part)
    if opts:
        return f"{joined},{json.dumps(opts, ensure_ascii=False)}"
    return joined


def _eval_single_string_list(
    context: _HtmlNode | dict[str, Any] | list[Any] | str,
    rule: str,
    *,
    preserve_breaks: bool,
    doc_root: _HtmlNode | None,
) -> list[str]:
    if not rule:
        if isinstance(context, str):
            return [context]
        if isinstance(context, _HtmlNode):
            return [context.outer_html()]
        return [_json_val_to_str(context)]

    # `{$.id}` or `{{$.book_id}}` JSON template interpolation inside string literals
    if _JSON_TEMPLATE_RE.search(rule):
        json_ctx = _extract_json_context(context)
        if json_ctx is None:
            return []
        missing = False

        def _sub_json(match: re.Match[str]) -> str:
            nonlocal missing
            jpath = match.group(1) or match.group(2)
            vals = eval_jsonpath(json_ctx, jpath)
            if not vals or vals[0] is None or vals[0] == "":
                missing = True
                return ""
            return _json_val_to_str(vals[0])

        rendered = _JSON_TEMPLATE_RE.sub(_sub_json, rule)
        return [] if missing else [rendered]

    # Literal URL rule (e.g. `https://...` without selectors)
    if rule.startswith(("http://", "https://")) and "@" not in rule and "$" not in rule:
        return [rule]

    # JSONPath rule or JSON dict/list context
    if _is_json_rule(rule) or isinstance(context, (dict, list)):
        json_ctx = _extract_json_context(context)
        if json_ctx is None:
            return []
        j_path = rule if _is_json_rule(rule) else f"$.{rule}"
        vals = eval_jsonpath(json_ctx, j_path)
        out: list[str] = []
        for item in vals:
            if isinstance(item, list):
                out.extend(_json_val_to_str(x) for x in item if x is not None)
            elif item is not None:
                out.append(_json_val_to_str(item))
        return [x for x in out if x != ""]

    dom_node = parse_html_dom(context) if isinstance(context, str) else context
    root_ref = doc_root or dom_node

    if _is_xpath_rule(rule):
        nodes, strs = eval_xpath(
            [dom_node],
            rule,
            doc_root=root_ref,
            preserve_breaks=preserve_breaks,
        )
        if strs is not None:
            return [s for s in strs if s and s.strip()]
        return [n_item.text(preserve_breaks=preserve_breaks) for n_item in nodes]

    if rule.lower().startswith("@css:"):
        sel, attr = _split_css_selector_and_attr(rule)
        nodes = ([dom_node] if attr else []) if not sel.strip() else select_css([dom_node], sel)
        ext = attr or "text"
        return [
            _extract_attr_from_node(n_item, ext, preserve_breaks=preserve_breaks)
            for n_item in nodes
        ]

    nodes, attr = eval_jsoup_chain_nodes([dom_node], rule)
    ext = attr or "text"
    return [
        _extract_attr_from_node(n_item, ext, preserve_breaks=preserve_breaks)
        for n_item in nodes
    ]


def _extract_json_context(context: Any) -> Any | None:
    if isinstance(context, (dict, list)):
        return context
    if isinstance(context, str):
        return _try_parse_json(context)
    if isinstance(context, _HtmlNode):
        return _try_parse_json(context.text())
    return None


# ---------------------------------------------------------------------------
# Smart Cover Extractor & Trial/Paywall Detector
# ---------------------------------------------------------------------------

def _is_placeholder_cover_url(url: str) -> bool:
    cleaned = (url or "").strip()
    if not cleaned:
        return True
    low = cleaned.lower()
    if low.startswith(("javascript:", "about:", "#")):
        return True
    return _PLACEHOLDER_COVER_RE.search(cleaned) is not None


def extract_smart_cover_url(
    context: _HtmlNode | dict[str, Any] | list[Any] | str,
    raw_rule: str,
    *,
    base_url: str = "",
    doc_root: _HtmlNode | None = None,
) -> str:
    """Evaluate `coverUrl` with automatic lazy-attribute fallback on `<img>` elements."""
    rule = _strip_untrusted_js(raw_rule)
    if not rule:
        return ""

    primary = evaluate_string_rule(
        context,
        rule,
        base_url=base_url,
        is_url=True,
        doc_root=doc_root,
    )
    if primary and not _is_placeholder_cover_url(primary):
        return primary

    # If HTML context, locate target `<img>` / `<amp-img>` node(s) and inspect lazy-load attributes
    if isinstance(context, (dict, list)):
        return ""
    dom_node = parse_html_dom(context) if isinstance(context, str) else context
    root_ref = doc_root or dom_node

    selector_part, rx_pat, rx_repl, rx_first = _split_regex_suffix(rule)
    img_nodes = _locate_cover_elements(dom_node, selector_part.strip(), doc_root=root_ref)
    for img in img_nodes:
        for attr_key in _LAZY_IMG_ATTRS:
            cand = img.attrs.get(attr_key, "").strip()
            if not cand:
                continue
            if rx_pat:
                cand = apply_legado_regex(cand, rx_pat, rx_repl, only_first=rx_first).strip()
            if not cand or _is_placeholder_cover_url(cand):
                continue
            resolved = urljoin(base_url, cand) if base_url else cand
            if not _is_placeholder_cover_url(resolved):
                return resolved
    return ""


def _locate_cover_elements(
    dom_node: _HtmlNode,
    selector_part: str,
    *,
    doc_root: _HtmlNode,
) -> list[_HtmlNode]:
    if not selector_part:
        return []
    for branch in _split_outside(selector_part, "||"):
        b = branch.strip()
        if not b:
            continue
        nodes: list[_HtmlNode] = []
        if _is_xpath_rule(b):
            stripped = re.sub(r"/@[A-Za-z0-9_:-]+\s*$", "", b)
            nodes, _ = eval_xpath([dom_node], stripped, doc_root=doc_root)
        elif b.lower().startswith("@css:"):
            sel, _ = _split_css_selector_and_attr(b)
            nodes = select_css([dom_node], sel)
        else:
            nodes, _ = eval_jsoup_chain_nodes([dom_node], b)
        if nodes:
            expanded: list[_HtmlNode] = []
            for n_item in nodes:
                if n_item.tag in ("img", "amp-img"):
                    expanded.append(n_item)
                else:
                    expanded.extend(
                        d for d in n_item.iter_descendants() if d.tag in ("img", "amp-img")
                    )
            if expanded:
                return expanded
    return []


def is_garbled_chapter_text(text: str) -> tuple[bool, str]:
    """Detect PUA font-obfuscation, replacement-char floods, mojibake, binary corruption, and code dumps."""
    if not text or not text.strip():
        return True, "章节正文为空"
    if "\x00" in text:
        return True, "章节正文包含空字节损坏内容"

    non_ws = re.sub(r"\s+", "", text)
    if not non_ws:
        return True, "章节正文为空"

    n_chars = len(non_ws)
    ctrl_count = sum(1 for ch in text if ord(ch) < 32 and ch not in ("\t", "\n", "\r"))
    if ctrl_count >= 4 or (ctrl_count >= 2 and ctrl_count / max(1, n_chars) >= 0.01):
        return True, "章节正文包含异常控制字符"

    repl_count = non_ws.count("\ufffd")
    if repl_count >= 5 or (repl_count >= 3 and repl_count / n_chars >= 0.008):
        return True, "章节正文包含大量解码乱码字符"

    pua_count = sum(
        1
        for ch in non_ws
        if (0xE000 <= ord(ch) <= 0xF8FF) or (0xF0000 <= ord(ch) <= 0x10FFFD)
    )
    if pua_count >= 8 or (pua_count >= 3 and pua_count / n_chars >= 0.01):
        return True, "章节正文存在字体加密乱码"

    if text.count("锟斤拷") >= 2 or text.count("烫烫烫") >= 2 or text.count("屯屯屯") >= 2:
        return True, "章节正文存在编码错位乱码"

    if _looks_like_utf8_as_gbk_mojibake(text):
        return True, "章节正文存在编码错位乱码"

    latin1_hits = len(_LATIN1_MOJIBAKE_RE.findall(text))
    if latin1_hits >= 6 and (latin1_hits * 2) / n_chars >= 0.02:
        return True, "章节正文存在字符集乱码"

    stripped = text.strip()
    if n_chars <= 400 and stripped.startswith("{") and stripped.endswith("}") and _JSON_ERROR_ENVELOPE_RE.match(stripped):
        return True, "章节返回异常接口错误数据"

    if n_chars <= 800 and len(_JS_DUMP_MARKERS_RE.findall(text)) >= 2:
        return True, "章节返回异常脚本代码"

    return False, ""


def strip_ad_snippets(text: str) -> str:
    """Remove zero-width spam, inline site-injection ads, and full-line ad/nav boilerplate."""
    if not text:
        return ""
    cleaned = _ZERO_WIDTH_SPAM_RE.sub("", text)
    cleaned = cleaned.replace("\r\n", "\n").replace("\r", "\n")
    out_lines: list[str] = []
    for raw_line in cleaned.split("\n"):
        line = raw_line.replace("\xa0", " ").replace("\u3000", " ").strip()
        line = re.sub(r"[ \t\f\v]+", " ", line)
        if not line:
            continue
        if any(pat.match(line) for pat in _AD_LINE_PATTERNS):
            continue
        for inline_pat in _INLINE_AD_PATTERNS:
            line = inline_pat.sub("", line)
        line = re.sub(r"[ \t\f\v]+", " ", line).strip()
        if not line:
            continue
        if any(pat.match(line) for pat in _AD_LINE_PATTERNS):
            continue
        out_lines.append(line)
    return "\n".join(out_lines)


def is_trial_or_truncated_text(text: str) -> bool:
    """Detect PUA font-obfuscated garbled text, mojibake, or VIP/trial paywall truncations."""
    if not text or not text.strip():
        return True
    non_ws = re.sub(r"\s+", "", text)
    if not non_ws:
        return True

    garbled, _ = is_garbled_chapter_text(text)
    if garbled:
        return True

    if _HARD_PAYWALL_RE.search(text):
        if len(non_ws) < 1500:
            return True
        tail_lines = "\n".join(line.strip() for line in text.strip().splitlines()[-4:])
        if _HARD_PAYWALL_RE.search(tail_lines):
            return True
    return False


def _strip_html_for_shell_check(raw_html: str) -> str:
    if not raw_html:
        return ""
    cleaned = _HTML_SCRIPT_STYLE_STRIP_RE.sub(" ", raw_html)
    cleaned = _HTML_TAG_STRIP_RE.sub("\n", cleaned)
    return html.unescape(cleaned).strip()


def is_antibot_challenge_html(
    html_text: str,
    *,
    resp_headers: Mapping[str, str] | None = None,
    status_code: int = 200,
) -> bool:
    """Return True if an HTTP response is a Cloudflare/WAF/anti-bot interstitial or error shell."""
    hdrs = {str(k).lower(): str(v) for k, v in (resp_headers or {}).items()}
    if hdrs.get("cf-mitigated", "").strip().lower() == "challenge":
        return True

    raw = str(html_text or "")
    if not raw.strip():
        return True

    if _ANTIBOT_HTML_ACTIVE_RE.search(raw):
        return True

    # Inspect <title> prefix for interstitial / error pages
    head_slice = raw[:8192]
    m_title = _HTML_TITLE_RE.search(head_slice)
    title_text = html.unescape(m_title.group(1)).strip() if m_title else ""
    if title_text and _ANTIBOT_TITLE_STRONG_RE.search(title_text):
        return True

    plain = _strip_html_for_shell_check(raw) if ("<" in raw and ">" in raw) else raw.strip()
    non_ws = re.sub(r"\s+", "", plain)
    if not non_ws:
        return True

    # Passive Cloudflare JSD footer scripts (`/cdn-cgi/challenge-platform/scripts/jsd/main.js`,
    # `challenges.cloudflare.com`) appear on real HTTP 200 pages; only reject when paired with a
    # challenge HTTP status, an error/interstitial <title>, or a tiny visible body (< 350 chars).
    if _ANTIBOT_HTML_PASSIVE_RE.search(raw):
        if (
            status_code in (403, 429, 503)
            or (title_text and _ERROR_TITLE_SHELL_RE.search(title_text))
            or len(non_ws) < 350
        ):
            return True

    if status_code in (403, 429, 503):
        server_hdr = hdrs.get("server", "").lower()
        low_plain = plain.lower()
        if (
            "cloudflare" in server_hdr
            or "ddos-guard" in server_hdr
            or "cloudflare" in low_plain
            or "challenge" in low_plain
            or "captcha" in low_plain
            or len(non_ws) <= 600
        ):
            return True

    if len(non_ws) < 2000 and _ANTIBOT_TEXT_STRONG_RE.search(plain):
        return True

    if title_text and _ERROR_TITLE_SHELL_RE.search(title_text) and len(non_ws) <= 800:
        return True

    if len(non_ws) <= 600 and _ERROR_SHELL_TEXT_RE.search(plain):
        return True

    return False


def is_invalid_chapter_content(content_text: str, content_html: str = "") -> tuple[bool, str]:
    """Validate extracted chapter body so anti-bot challenges, garble, or empty shells are never cached."""
    raw_text = str(content_text or "")
    raw_html = str(content_html or "")

    if raw_html and _ANTIBOT_HTML_ACTIVE_RE.search(raw_html):
        return True, "检测到反爬或安全验证页面"

    if raw_html:
        m_title = _HTML_TITLE_RE.search(raw_html[:8192])
        if m_title:
            title_text = html.unescape(m_title.group(1)).strip()
            if title_text and _ANTIBOT_TITLE_STRONG_RE.search(title_text):
                return True, "检测到反爬或安全验证页面"

    effective_text = raw_text.strip()
    if not effective_text and raw_html:
        effective_text = _strip_html_for_shell_check(raw_html)

    non_ws = re.sub(r"\s+", "", effective_text)
    if not non_ws:
        return True, "章节正文为空"

    if _NON_WORD_ONLY_RE.match(non_ws):
        return True, "章节正文仅含无效符号"

    if len(non_ws) < 350 and (
        (raw_html and _ANTIBOT_HTML_PASSIVE_RE.search(raw_html))
        or _ANTIBOT_HTML_PASSIVE_RE.search(effective_text)
    ):
        return True, "检测到反爬或安全验证页面"

    if len(non_ws) < 2000 and _ANTIBOT_TEXT_STRONG_RE.search(effective_text):
        return True, "检测到 Cloudflare 或反爬校验内容"

    if len(non_ws) <= 600 and _ERROR_SHELL_TEXT_RE.search(effective_text):
        return True, "检测到错误页空壳内容"

    garbled, garble_reason = is_garbled_chapter_text(effective_text)
    if garbled:
        return True, garble_reason

    return False, ""


# ---------------------------------------------------------------------------
# Explore Categories & Source Engine
# ---------------------------------------------------------------------------

def _derive_source_id(source_cfg: dict[str, Any]) -> str:
    explicit = str(source_cfg.get("source_id") or "").strip()
    if explicit:
        return explicit
    base = str(source_cfg.get("bookSourceUrl") or source_cfg.get("bookSourceName") or "legado")
    host = (urlsplit(base).hostname or "").lower()
    digest = hashlib.sha256(base.encode("utf-8")).hexdigest()[:8]
    if host:
        slug = re.sub(r"[^a-z0-9]+", "_", host).strip("_")
        return f"{slug}_{digest}"
    return f"legado_{digest}"


def _parse_source_headers(source_cfg: dict[str, Any]) -> dict[str, str]:
    headers: dict[str, str] = {"User-Agent": DEFAULT_USER_AGENT}
    raw_hdr = source_cfg.get("header")
    parsed_dict: dict[str, Any] | None = None
    if isinstance(raw_hdr, dict):
        parsed_dict = raw_hdr
    elif isinstance(raw_hdr, str) and raw_hdr.strip():
        parsed_dict = _parse_options_dict(raw_hdr.strip())
    if parsed_dict:
        for k, v in parsed_dict.items():
            if k and v is not None:
                headers[str(k).strip()] = str(v).strip()
    return headers


def parse_explore_categories(source_cfg: dict[str, Any]) -> list[dict[str, str]]:
    """Parse `categories` list or Legado `exploreUrl` (JSON array or `标题::URL` pairs)."""
    if not isinstance(source_cfg, dict):
        return []
    base_url = str(source_cfg.get("bookSourceUrl") or "").strip()
    results: list[dict[str, str]] = []
    seen_urls: set[str] = set()

    def _add_entry(raw_title: str, raw_url: str, explicit_cat: str = "") -> None:
        title = str(raw_title or "").strip()
        url_str = str(raw_url or "").strip()
        if not title or not url_str:
            return
        full_url = _urljoin_preserving_options(base_url, url_str) if base_url else url_str
        dedup_key = f"{title}::{full_url}"
        if dedup_key in seen_urls:
            return
        seen_urls.add(dedup_key)
        std_cat = explicit_cat.strip() if explicit_cat else ""
        if not std_cat or std_cat == "all":
            std_cat = normalize_category_key(title)
        results.append({
            "name": title,
            "standard_cat": std_cat,
            "url": full_url,
        })

    raw_cats = source_cfg.get("categories")
    if isinstance(raw_cats, list) and raw_cats:
        for item in raw_cats:
            if isinstance(item, dict):
                _add_entry(
                    item.get("name") or item.get("title") or "",
                    item.get("url") or "",
                    str(item.get("standard_cat") or ""),
                )
        if results:
            return results

    raw_explore = source_cfg.get("exploreUrl")
    if isinstance(raw_explore, list):
        for item in raw_explore:
            if isinstance(item, dict):
                _add_entry(item.get("title") or item.get("name") or "", item.get("url") or "")
        return results

    if isinstance(raw_explore, str) and raw_explore.strip():
        explore_str = _strip_untrusted_js(raw_explore).strip()
        if explore_str.startswith("["):
            try:
                arr = json.loads(explore_str)
            except json.JSONDecodeError:
                arr = None
            if isinstance(arr, list):
                for item in arr:
                    if isinstance(item, dict):
                        _add_entry(item.get("title") or item.get("name") or "", item.get("url") or "")
                return results

        for line in re.split(r"(?:\r?\n|&&)+", explore_str):
            token = line.strip()
            if "::" not in token:
                continue
            title_part, url_part = token.split("::", 1)
            _add_entry(title_part, url_part)

    return results


def _has_valid_image_magic(data: bytes) -> bool:
    if len(data) < MIN_COVER_BYTES:
        return False
    if data.startswith(b"\xff\xd8\xff"):
        return True
    if data.startswith(b"\x89PNG"):
        return True
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return True
    if data.startswith(b"GIF8"):
        return True
    return False


def _clean_author_name(raw_author: str) -> str:
    cleaned = _clean_inline_ws(raw_author)
    cleaned = re.sub(r"^(?:作\s*者|著\s*者|撰\s*者|by)\s*[:：/／|\s]\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*(?:著|编著|撰)$", "", cleaned) if len(cleaned) > 3 else cleaned
    return cleaned.strip()


def _normalize_chapter_paragraphs(
    raw_segments: list[str],
    *,
    chapter_title: str = "",
    replace_regex: str = "",
    is_subpage: bool = False,
) -> list[str]:
    joined_raw = "\n".join(seg for seg in raw_segments if seg)
    if not joined_raw:
        return []

    # Strip embedded <script>/<style> blocks if `@html`/`@all` returned markup
    if "<" in joined_raw and ">" in joined_raw:
        joined_raw = re.sub(
            r"<(script|style|noscript|iframe)\b[^>]*>.*?</\1\s*>",
            "",
            joined_raw,
            flags=re.IGNORECASE | re.DOTALL,
        )
        joined_raw = re.sub(r"<br\s*/?>", "\n", joined_raw, flags=re.IGNORECASE)
        joined_raw = re.sub(
            r"</?(?:p|div|section|article|li|tr|blockquote|h[1-6]|hr)\b[^>]*>",
            "\n",
            joined_raw,
            flags=re.IGNORECASE,
        )
        joined_raw = re.sub(r"<[^>]+>", "", joined_raw)

    unescaped = html.unescape(joined_raw)
    unescaped = _ZERO_WIDTH_SPAM_RE.sub("", unescaped)
    unescaped = unescaped.replace("\r\n", "\n").replace("\r", "\n")

    if replace_regex:
        unescaped = _apply_content_replace_regex(unescaped, replace_regex, chapter_title=chapter_title)

    clean_title = _clean_inline_ws(chapter_title)
    paragraphs: list[str] = []
    for idx, raw_line in enumerate(unescaped.split("\n")):
        line = raw_line.replace("\xa0", " ").replace("\u3000", " ").strip()
        line = re.sub(r"[ \t\f\v]+", " ", line)
        if not line:
            continue
        if any(pat.match(line) for pat in _AD_LINE_PATTERNS):
            continue
        for inline_pat in _INLINE_AD_PATTERNS:
            line = inline_pat.sub("", line)
        line = re.sub(r"[ \t\f\v]+", " ", line).strip()
        if not line:
            continue
        if any(pat.match(line) for pat in _AD_LINE_PATTERNS):
            continue
        # Drop duplicate chapter heading line on stitched subpages (or exact first-line title echo)
        if clean_title and idx == 0:
            normalized_line = re.sub(r"\s*[\(（\[][0-9]+\s*/\s*[0-9]+[\)）\]]\s*$", "", line)
            is_subpage_echo = (
                is_subpage
                and clean_title in normalized_line
                and len(line) <= len(clean_title) + 12
            )
            if normalized_line == clean_title or is_subpage_echo:
                continue
        paragraphs.append(line)
    return paragraphs


def _apply_content_replace_regex(text: str, raw_replace: str, *, chapter_title: str = "") -> str:
    cur = text
    safe_title = re.escape(chapter_title.strip()) if chapter_title.strip() else ""
    for item in str(raw_replace).splitlines():
        rule = item.strip()
        if not rule:
            continue
        if safe_title:
            rule = rule.replace("{{book.durChapterTitle}}", safe_title).replace("{{title}}", safe_title)
        else:
            rule = rule.replace("{{book.durChapterTitle}}", r"[^\n]{0,0}").replace("{{title}}", r"[^\n]{0,0}")

        if rule.startswith("##"):
            _, pat, repl, first_only = _split_regex_suffix(rule)
            cur = apply_legado_regex(cur, pat, repl, only_first=first_only)
        elif "##" in rule:
            pat_part, repl_part = rule.split("##", 1)
            cur = apply_legado_regex(cur, pat_part, repl_part, only_first=False)
        else:
            cur = apply_legado_regex(cur, rule, "", only_first=False)
    return cur


class LegadoSourceEngine:
    """Declarative Legado 3.0 book-source execution engine with injectable HTTP transport."""

    def __init__(
        self,
        source_cfg: dict[str, Any],
        *,
        fetch_fn: FetchFn | None = None,
        proxy: str | None = None,
    ) -> None:
        if not isinstance(source_cfg, dict):
            raise TypeError("source_cfg 必须为字典")
        self.source_cfg = source_cfg
        self.source_id = _derive_source_id(source_cfg)
        self.source_name = str(source_cfg.get("bookSourceName") or self.source_id).strip()
        self.base_url = str(source_cfg.get("bookSourceUrl") or "").strip()
        self.charset = str(source_cfg.get("charset") or "utf-8").strip() or "utf-8"
        self._fetch_fn = fetch_fn
        self._proxy = proxy
        self._base_headers = _parse_source_headers(source_cfg)
        self.last_status_code: int = 0
        self.last_error_kind: str = ""

    def list_categories(self) -> list[dict[str, str]]:
        return parse_explore_categories(self.source_cfg)

    def _request(
        self,
        raw_target_url: str,
        *,
        keyword: str = "",
        page: int = 1,
        default_method: str = "GET",
        default_body: str = "",
        default_charset: str = "",
        extra_headers: dict[str, str] | None = None,
        timeout: float = 12.0,
        max_bytes: int = MAX_RESPONSE_BYTES,
        cancel: Callable[[], bool] | None = None,
    ) -> tuple[int, str, bytes, dict[str, str], str]:
        self.last_status_code = 0
        self.last_error_kind = ""
        _check_cancel(cancel)
        resolved_raw = _urljoin_preserving_options(self.base_url, raw_target_url) if self.base_url else raw_target_url
        url_template, opts = split_legado_url_and_options(resolved_raw)

        req_charset = str(opts.get("charset") or default_charset or self.charset or "utf-8").strip()
        method = str(opts.get("method") or default_method or "GET").strip().upper()
        body_template = str(opts["body"]) if "body" in opts and opts["body"] is not None else default_body

        rendered_url = render_url_template(
            url_template,
            keyword=keyword,
            page=page,
            charset=req_charset,
            raw_keyword=False,
        )
        if self.base_url and not rendered_url.startswith(("http://", "https://")):
            rendered_url = urljoin(self.base_url, rendered_url)

        headers = dict(self._base_headers)
        opt_headers = opts.get("headers")
        if isinstance(opt_headers, str):
            opt_headers = _parse_options_dict(opt_headers)
        if isinstance(opt_headers, dict):
            for k, v in opt_headers.items():
                if k and v is not None:
                    headers[str(k).strip()] = str(v).strip()
        if extra_headers:
            headers.update(extra_headers)
        if "Referer" not in headers and "referer" not in headers and self.base_url.startswith(("http://", "https://")):
            headers["Referer"] = self.base_url

        body_bytes: bytes | None = None
        if method == "POST":
            is_json_body = body_template.lstrip().startswith("{")
            rendered_body = render_url_template(
                body_template,
                keyword=keyword,
                page=page,
                charset=req_charset,
                raw_keyword=is_json_body,
            )
            enc = _query_encoding_name(req_charset)
            body_bytes = rendered_body.encode(enc, errors="replace")
            if not any(k.lower() == "content-type" for k in headers):
                if is_json_body:
                    headers["Content-Type"] = f"application/json; charset={enc}"
                else:
                    headers["Content-Type"] = "application/x-www-form-urlencoded"

        # Always enforce URL scheme, zero credentials, banned host suffixes, and IP literal safety!
        normalized_url, _, _ = _validate_url_syntax_and_host(rendered_url)

        if self._fetch_fn is not None:
            status, final_url, raw, resp_headers = self._fetch_fn(
                normalized_url,
                method,
                headers,
                body_bytes,
                float(timeout),
                self._proxy,
            )
            _validate_url_syntax_and_host(final_url or normalized_url)
            norm_headers = {str(k).lower(): str(v) for k, v in (resp_headers or {}).items()}
            code = int(status)
            payload = bytes(raw or b"")
            self.last_status_code = code
            if code >= 400:
                self.last_error_kind = f"http_{code}"
            elif not payload:
                self.last_error_kind = "empty_body"
            return code, final_url or normalized_url, payload, norm_headers, req_charset

        status, final_url, raw, norm_headers = _default_http_fetch(
            normalized_url,
            method,
            headers,
            body_bytes,
            float(timeout),
            self._proxy,
            max_bytes=max_bytes,
            cancel=cancel,
        )
        self.last_status_code = int(status)
        if int(status) >= 400:
            self.last_error_kind = f"http_{int(status)}"
        elif not raw:
            self.last_error_kind = "empty_body"
        return status, final_url, raw, norm_headers, req_charset

    def _parse_book_hits(
        self,
        text: str,
        final_url: str,
        rule_block: dict[str, Any],
        fallback_block: dict[str, Any] | None = None,
    ) -> list[LegadoBookHit]:
        fb = fallback_block or {}
        list_rule = str(rule_block.get("bookList") or fb.get("bookList") or "").strip()
        if not list_rule:
            return []

        json_doc = _try_parse_json(text)
        doc_ctx: Any = json_doc if json_doc is not None else parse_html_dom(text)
        doc_root = doc_ctx if isinstance(doc_ctx, _HtmlNode) else None

        raw_items = evaluate_list_rule(doc_ctx, list_rule, doc_root=doc_root)
        hits: list[LegadoBookHit] = []
        seen_urls: set[str] = set()

        def _rule(key: str) -> str:
            return str(rule_block.get(key) or fb.get(key) or "").strip()

        name_rule = _rule("name")
        author_rule = _rule("author")
        url_rule = _rule("bookUrl")
        cover_rule = _rule("coverUrl")
        kind_rule = _rule("kind")
        intro_rule = _rule("intro")
        latest_rule = _rule("lastChapter")

        for item in raw_items:
            title = evaluate_string_rule(item, name_rule, doc_root=doc_root) if name_rule else ""
            title = _clean_inline_ws(title)
            if not title:
                continue

            if url_rule:
                b_url = evaluate_string_rule(
                    item,
                    url_rule,
                    base_url=final_url,
                    is_url=True,
                    doc_root=doc_root,
                )
            elif isinstance(item, _HtmlNode) and item.tag == "a" and item.attrs.get("href"):
                b_url = urljoin(final_url, item.attrs["href"])
            else:
                b_url = ""

            if not b_url or b_url in seen_urls:
                continue
            seen_urls.add(b_url)

            author = _clean_author_name(
                evaluate_string_rule(item, author_rule, doc_root=doc_root) if author_rule else ""
            )
            cover_url = (
                extract_smart_cover_url(item, cover_rule, base_url=final_url, doc_root=doc_root)
                if cover_rule
                else ""
            )
            kind = _clean_inline_ws(
                evaluate_string_rule(item, kind_rule, doc_root=doc_root) if kind_rule else ""
            )
            intro = _clean_inline_ws(
                evaluate_string_rule(item, intro_rule, doc_root=doc_root) if intro_rule else ""
            )
            latest = _clean_inline_ws(
                evaluate_string_rule(item, latest_rule, doc_root=doc_root) if latest_rule else ""
            )
            hits.append(
                LegadoBookHit(
                    source_id=self.source_id,
                    source_name=self.source_name,
                    title=title,
                    author=author,
                    book_url=b_url,
                    cover_url=cover_url,
                    kind=kind,
                    intro=intro,
                    latest_chapter=latest,
                )
            )
        return hits

    def explore(
        self,
        category_url: str,
        *,
        page: int = 1,
        cancel: Callable[[], bool] | None = None,
        timeout: float = 12.0,
    ) -> list[LegadoBookHit]:
        if not category_url or not str(category_url).strip():
            return []
        status, final_url, raw, resp_headers, req_charset = self._request(
            str(category_url).strip(),
            page=max(1, int(page)),
            timeout=timeout,
            cancel=cancel,
        )
        if status >= 400 or not raw:
            return []
        text = decode_response_bytes(raw, resp_headers, hint_charset=req_charset)
        if is_antibot_challenge_html(text, resp_headers=resp_headers, status_code=status):
            self.last_error_kind = "antibot_challenge"
            return []
        rule_explore = self.source_cfg.get("ruleExplore") or {}
        rule_search = self.source_cfg.get("ruleSearch") or {}
        return self._parse_book_hits(text, final_url, rule_explore, fallback_block=rule_search)

    def search(
        self,
        keyword: str,
        *,
        page: int = 1,
        cancel: Callable[[], bool] | None = None,
        timeout: float = 12.0,
    ) -> list[LegadoBookHit]:
        kw = (keyword or "").strip()
        if not kw:
            return []
        search_url = _strip_untrusted_js(str(self.source_cfg.get("searchUrl") or "")).strip()
        if not search_url:
            return []

        default_method = str(self.source_cfg.get("searchMethod") or "GET").strip().upper()
        default_body = str(self.source_cfg.get("searchBody") or "")
        status, final_url, raw, resp_headers, req_charset = self._request(
            search_url,
            keyword=kw,
            page=max(1, int(page)),
            default_method=default_method,
            default_body=default_body,
            timeout=timeout,
            cancel=cancel,
        )
        if status >= 400 or not raw:
            return []
        text = decode_response_bytes(raw, resp_headers, hint_charset=req_charset)
        if is_antibot_challenge_html(text, resp_headers=resp_headers, status_code=status):
            self.last_error_kind = "antibot_challenge"
            return []
        rule_search = self.source_cfg.get("ruleSearch") or {}
        hits = self._parse_book_hits(text, final_url, rule_search)
        if hits:
            return hits

        # Handle direct 302 redirect to book detail page on exact single-book search match
        rule_info = self.source_cfg.get("ruleBookInfo") or {}
        info_name_rule = str(rule_info.get("name") or "").strip()
        if info_name_rule:
            json_doc = _try_parse_json(text)
            ctx: Any = json_doc if json_doc is not None else parse_html_dom(text)
            doc_root = ctx if isinstance(ctx, _HtmlNode) else None
            direct_title = _clean_inline_ws(evaluate_string_rule(ctx, info_name_rule, doc_root=doc_root))
            toc_rule = str((self.source_cfg.get("ruleToc") or {}).get("chapterList") or "").strip()
            has_toc_or_redirect = bool(
                (toc_rule and evaluate_list_rule(ctx, toc_rule, doc_root=doc_root))
                or str(rule_info.get("tocUrl") or "").strip()
            )
            if direct_title and has_toc_or_redirect:
                author = _clean_author_name(
                    evaluate_string_rule(ctx, str(rule_info.get("author") or ""), doc_root=doc_root)
                )
                cover = extract_smart_cover_url(
                    ctx,
                    str(rule_info.get("coverUrl") or ""),
                    base_url=final_url,
                    doc_root=doc_root,
                )
                intro = _clean_inline_ws(
                    evaluate_string_rule(ctx, str(rule_info.get("intro") or ""), doc_root=doc_root)
                )
                kind = _clean_inline_ws(
                    evaluate_string_rule(ctx, str(rule_info.get("kind") or ""), doc_root=doc_root)
                )
                return [
                    LegadoBookHit(
                        source_id=self.source_id,
                        source_name=self.source_name,
                        title=direct_title,
                        author=author,
                        book_url=final_url,
                        cover_url=cover,
                        kind=kind,
                        intro=intro,
                    )
                ]
        return []

    def fetch_book_info_and_toc(
        self,
        book_url: str,
        *,
        fallback_hit: LegadoBookHit | None = None,
        cancel: Callable[[], bool] | None = None,
        timeout: float = 15.0,
    ) -> tuple[BookMetadata, list[LegadoChapterRef]]:
        status, final_book_url, raw, resp_headers, req_charset = self._request(
            book_url,
            timeout=timeout,
            cancel=cancel,
        )
        if status >= 400 or not raw:
            raise ValueError(f"获取书籍详情失败 (HTTP {status}): {book_url}")

        info_text = decode_response_bytes(raw, resp_headers, hint_charset=req_charset)
        info_json = _try_parse_json(info_text)
        info_ctx: Any = info_json if info_json is not None else parse_html_dom(info_text)
        info_root = info_ctx if isinstance(info_ctx, _HtmlNode) else None

        rule_info = self.source_cfg.get("ruleBookInfo") or {}

        def _info_val(key: str, *, is_url: bool = False) -> str:
            r = str(rule_info.get(key) or "").strip()
            if not r:
                return ""
            return evaluate_string_rule(
                info_ctx,
                r,
                base_url=final_book_url,
                is_url=is_url,
                preserve_breaks=(key == "intro"),
                doc_root=info_root,
            )

        title = _clean_inline_ws(_info_val("name")) or (fallback_hit.title if fallback_hit else "")
        author = _clean_author_name(_info_val("author")) or (
            _clean_author_name(fallback_hit.author) if fallback_hit else ""
        )
        raw_kind = _clean_inline_ws(_info_val("kind")) or (fallback_hit.kind if fallback_hit else "")
        intro = _info_val("intro").strip() or (fallback_hit.intro if fallback_hit else "")

        cover_rule = str(rule_info.get("coverUrl") or "").strip()
        cover_url = (
            extract_smart_cover_url(info_ctx, cover_rule, base_url=final_book_url, doc_root=info_root)
            if cover_rule
            else ""
        )
        if not cover_url and fallback_hit and not _is_placeholder_cover_url(fallback_hit.cover_url):
            cover_url = fallback_hit.cover_url

        meta = BookMetadata(
            title=title or "未命名书籍",
            authors=(author,) if author else (),
            category=normalize_category_key(raw_kind),
            description=intro,
            source_id=self.source_id,
            source_name=self.source_name,
            source_url=final_book_url,
            cover_url=cover_url,
            format_hint="epub",
        )

        # Resolve TOC start document (inline on book page or redirected via `tocUrl`)
        toc_url_target = _info_val("tocUrl", is_url=True)
        toc_ctx: Any = info_ctx
        toc_page_url = final_book_url
        if toc_url_target and _strip_fragment(toc_url_target) != _strip_fragment(final_book_url):
            t_status, t_final, t_raw, t_headers, t_charset = self._request(
                toc_url_target,
                extra_headers={"Referer": final_book_url},
                timeout=timeout,
                cancel=cancel,
            )
            if t_status < 400 and t_raw:
                t_text = decode_response_bytes(t_raw, t_headers, hint_charset=t_charset)
                t_json = _try_parse_json(t_text)
                toc_ctx = t_json if t_json is not None else parse_html_dom(t_text)
                toc_page_url = t_final

        chapters = self._collect_paginated_toc(
            toc_ctx,
            toc_page_url,
            referer=final_book_url,
            timeout=timeout,
            cancel=cancel,
        )
        return meta, chapters

    def _collect_paginated_toc(
        self,
        first_ctx: Any,
        first_url: str,
        *,
        referer: str,
        timeout: float,
        cancel: Callable[[], bool] | None,
    ) -> list[LegadoChapterRef]:
        rule_toc = self.source_cfg.get("ruleToc") or {}
        list_rule = str(rule_toc.get("chapterList") or "").strip()
        if not list_rule:
            return []
        name_rule = str(rule_toc.get("chapterName") or "text").strip()
        url_rule = str(rule_toc.get("chapterUrl") or "href").strip()
        next_toc_rule = str(rule_toc.get("nextTocUrl") or "").strip()

        raw_chapters: list[tuple[str, str]] = []
        seen_chapter_urls: set[str] = set()
        visited_pages: set[str] = {_strip_fragment(first_url)}
        pending_next_urls: list[str] = []

        cur_ctx = first_ctx
        cur_url = first_url
        toc_budget_s = max(float(timeout) * 2.0, 8.0)
        toc_started = time.monotonic()

        for _page_idx in range(MAX_TOC_PAGES):
            _check_cancel(cancel)
            doc_root = cur_ctx if isinstance(cur_ctx, _HtmlNode) else None
            items = evaluate_list_rule(cur_ctx, list_rule, doc_root=doc_root)

            added_on_page = 0
            for item in items:
                ch_title = _clean_inline_ws(evaluate_string_rule(item, name_rule, doc_root=doc_root))
                ch_url = evaluate_string_rule(
                    item,
                    url_rule,
                    base_url=cur_url,
                    is_url=True,
                    doc_root=doc_root,
                )
                if not ch_url or ch_url.endswith("#"):
                    continue
                if not ch_title and isinstance(item, _HtmlNode):
                    ch_title = _clean_inline_ws(item.text())
                if not ch_title:
                    continue
                if ch_url in seen_chapter_urls:
                    continue
                seen_chapter_urls.add(ch_url)
                raw_chapters.append((ch_title, ch_url))
                added_on_page += 1

            if not next_toc_rule:
                break

            if isinstance(cur_ctx, _HtmlNode):
                discovered = _extract_next_page_urls(
                    cur_ctx,
                    next_toc_rule,
                    base_url=cur_url,
                    visited=visited_pages,
                    allow_multi_queue=True,
                )
            else:
                cands = evaluate_string_list(cur_ctx, next_toc_rule, base_url=cur_url, is_url=True)
                discovered = [u for u in cands if _strip_fragment(u) not in visited_pages]

            for u in discovered:
                canon = _strip_fragment(u)
                if canon and canon not in visited_pages and u not in pending_next_urls:
                    pending_next_urls.append(u)

            if not pending_next_urls or (added_on_page == 0 and _page_idx > 0):
                break

            remaining_budget_s = toc_budget_s - (time.monotonic() - toc_started)
            if remaining_budget_s <= 0.0:
                break

            next_url = pending_next_urls.pop(0)
            visited_pages.add(_strip_fragment(next_url))
            page_timeout = min(max(0.05, float(timeout)), max(0.05, remaining_budget_s))
            try:
                n_status, n_final, n_raw, n_headers, n_charset = self._request(
                    next_url,
                    extra_headers={"Referer": cur_url or referer},
                    timeout=page_timeout,
                    cancel=cancel,
                )
            except InterruptedError:
                raise
            except Exception:
                break
            if n_status >= 400 or not n_raw:
                break
            visited_pages.add(_strip_fragment(n_final))
            n_text = decode_response_bytes(n_raw, n_headers, hint_charset=n_charset)
            n_json = _try_parse_json(n_text)
            cur_ctx = n_json if n_json is not None else parse_html_dom(n_text)
            cur_url = n_final

        return [
            LegadoChapterRef(index=idx, title=c_title, url=c_url)
            for idx, (c_title, c_url) in enumerate(raw_chapters)
        ]

    def fetch_chapter_content(
        self,
        chapter_url: str,
        *,
        index: int = 0,
        title: str = "",
        cancel: Callable[[], bool] | None = None,
        timeout: float = 15.0,
    ) -> ChapterNode:
        rule_content = self.source_cfg.get("ruleContent") or {}
        content_rule = str(rule_content.get("content") or "").strip()
        if not content_rule:
            raise ValueError(f"书源 {self.source_name} 缺少正文规则 ruleContent.content")
        next_content_rule = str(rule_content.get("nextContentUrl") or "").strip()
        replace_regex = str(rule_content.get("replaceRegex") or "").strip()

        all_paragraphs: list[str] = []
        visited_urls: set[str] = set()
        cur_target = chapter_url
        first_final_url = ""
        resolved_title = title.strip()

        for sub_idx in range(MAX_CHAPTER_SUBPAGES):
            _check_cancel(cancel)
            canon_target = _strip_fragment(
                urljoin(self.base_url, cur_target) if self.base_url else cur_target
            )
            if canon_target in visited_urls:
                break
            visited_urls.add(canon_target)

            status, final_url, raw, resp_headers, req_charset = self._request(
                cur_target,
                timeout=timeout,
                cancel=cancel,
            )
            if status >= 400 or not raw:
                if sub_idx == 0:
                    raise ValueError(f"获取章节正文失败 (HTTP {status}): {chapter_url}")
                break

            if sub_idx == 0:
                first_final_url = final_url
            visited_urls.add(_strip_fragment(final_url))

            page_text = decode_response_bytes(raw, resp_headers, hint_charset=req_charset)
            cf_mitigated = ""
            for hk, hv in (resp_headers or {}).items():
                if str(hk).lower() == "cf-mitigated":
                    cf_mitigated = str(hv).strip().lower()
                    break
            if cf_mitigated == "challenge":
                raise ValueError(f"章节页面触发反爬或错误页校验: {final_url or cur_target}")

            page_json = _try_parse_json(page_text)
            ctx: Any = page_json if page_json is not None else parse_html_dom(page_text)
            doc_root = ctx if isinstance(ctx, _HtmlNode) else None

            if not resolved_title and isinstance(ctx, _HtmlNode):
                h1_nodes = select_css([ctx], "h1")
                if h1_nodes:
                    resolved_title = _clean_inline_ws(h1_nodes[0].text())

            segments = evaluate_string_list(
                ctx,
                content_rule,
                preserve_breaks=True,
                doc_root=doc_root,
            )
            sub_paragraphs = _normalize_chapter_paragraphs(
                segments,
                chapter_title=resolved_title,
                replace_regex=replace_regex,
                is_subpage=(sub_idx > 0),
            )
            sub_body = "\n\n".join(sub_paragraphs)
            has_valid_sub = (
                sum(len(p) for p in sub_paragraphs) >= 60
                and not is_invalid_chapter_content(sub_body)[0]
            )
            if not has_valid_sub and is_antibot_challenge_html(
                page_text, resp_headers=resp_headers, status_code=status
            ):
                raise ValueError(f"章节页面触发反爬或错误页校验: {final_url or cur_target}")
            all_paragraphs.extend(sub_paragraphs)

            if not next_content_rule:
                break

            next_url = ""
            if isinstance(ctx, _HtmlNode):
                cands = _extract_next_page_urls(
                    ctx,
                    next_content_rule,
                    base_url=final_url,
                    visited=visited_urls,
                    allow_multi_queue=False,
                )
                next_url = cands[0] if cands else ""
            else:
                cands = evaluate_string_list(ctx, next_content_rule, base_url=final_url, is_url=True)
                for cand in cands:
                    if _strip_fragment(cand) not in visited_urls:
                        next_url = cand
                        break

            if not next_url:
                break
            cur_target = next_url

        final_title = resolved_title or f"第 {index + 1} 章"
        content_text = "\n\n".join(all_paragraphs)
        content_html = "\n".join(f"<p>{html.escape(p)}</p>" for p in all_paragraphs)
        invalid_body, invalid_reason = is_invalid_chapter_content(content_text, content_html)
        if invalid_body:
            raise ValueError(f"章节正文校验失败（{invalid_reason}）: {first_final_url or chapter_url}")
        blocks = [BlockNode(kind="p", text=p) for p in all_paragraphs]
        return ChapterNode(
            index=index,
            title=final_title,
            content_text=content_text,
            content_html=content_html,
            level=1,
            source_url=first_final_url or chapter_url,
            blocks=blocks,
        )

    def fetch_cover_bytes(
        self,
        cover_url: str,
        *,
        referer: str = "",
        cancel: Callable[[], bool] | None = None,
        timeout: float = 10.0,
    ) -> bytes:
        """Fetch cover image bytes with same-origin Referer and magic-byte verification."""
        cleaned = (cover_url or "").strip()
        if not cleaned or _is_placeholder_cover_url(cleaned):
            return b""
        resolved = urljoin(self.base_url, cleaned) if self.base_url else cleaned
        if _is_placeholder_cover_url(resolved):
            return b""

        parsed = urlsplit(resolved)
        if not parsed.scheme or not parsed.netloc:
            return b""
        effective_referer = referer.strip() if referer and referer.strip() else f"{parsed.scheme}://{parsed.netloc}/"

        try:
            status, _, raw, _, _ = self._request(
                resolved,
                extra_headers={
                    "Referer": effective_referer,
                    "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
                },
                timeout=timeout,
                max_bytes=MAX_COVER_BYTES,
                cancel=cancel,
            )
        except InterruptedError:
            raise
        except Exception:
            return b""

        if status != 200 or not _has_valid_image_magic(raw):
            return b""
        return raw


def _strip_fragment(url: str) -> str:
    if not url:
        return ""
    p = urlsplit(url)
    return urlunsplit((p.scheme.lower(), p.netloc.lower(), p.path, p.query, ""))


def _extract_next_page_urls(
    dom: _HtmlNode,
    raw_rule: str,
    *,
    base_url: str,
    visited: set[str],
    allow_multi_queue: bool,
) -> list[str]:
    """Extract next-page URL(s) while avoiding chapter-boundary links (`下一章` / `目录`)."""
    rule = _strip_untrusted_js(raw_rule)
    if not rule:
        return []

    selector_part, rx_pat, rx_repl, rx_first = _split_regex_suffix(rule)

    # Try locating underlying anchor/option elements first so link text can disambiguate
    matched_elements = _locate_pagination_elements(dom, selector_part.strip())
    if matched_elements:
        preferred: list[str] = []
        fallback: list[str] = []
        for el in matched_elements:
            label = _clean_inline_ws(el.text())
            if not allow_multi_queue and _STOP_CHAPTER_NAV_RE.match(label):
                continue
            raw_href = el.attrs.get("href") or el.attrs.get("value") or ""
            if rx_pat:
                raw_href = apply_legado_regex(raw_href, rx_pat, rx_repl, only_first=rx_first)
            raw_href = raw_href.strip()
            if not raw_href or raw_href.startswith(("#", "javascript:", "about:")):
                continue
            full = urljoin(base_url, raw_href)
            if _strip_fragment(full) in visited:
                continue
            if _NEXT_PAGE_LABEL_RE.match(label) or "下一页" in label or "下页" in label:
                preferred.append(full)
            elif not _STOP_CHAPTER_NAV_RE.match(label):
                fallback.append(full)
        if preferred:
            return [preferred[0]]
        if allow_multi_queue:
            return fallback
        return [fallback[0]] if len(matched_elements) == 1 and fallback else []

    # Fallback to direct string-list rule evaluation
    urls = evaluate_string_list(dom, rule, base_url=base_url, is_url=True, doc_root=dom)
    fresh = [u for u in urls if not u.endswith("#") and _strip_fragment(u) not in visited]
    if allow_multi_queue:
        return fresh
    return [fresh[0]] if fresh else []


def _locate_pagination_elements(dom: _HtmlNode, selector_part: str) -> list[_HtmlNode]:
    for branch in _split_outside(selector_part, "||"):
        b = branch.strip()
        if not b:
            continue
        nodes: list[_HtmlNode] = []
        if _is_xpath_rule(b):
            stripped = re.sub(r"/@(?:href|value)\s*$", "", b)
            nodes, strs = eval_xpath([dom], stripped, doc_root=dom)
            if strs is not None:
                continue
        elif b.lower().startswith("@css:"):
            sel, _ = _split_css_selector_and_attr(b)
            nodes = select_css([dom], sel)
        else:
            nodes, _ = eval_jsoup_chain_nodes([dom], b)
        if nodes:
            return nodes
    return []
