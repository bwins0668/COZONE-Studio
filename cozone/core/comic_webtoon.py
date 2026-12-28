"""WEBTOON (繁體中文) as a comic source (v1.0): the official free episodes, read from the public pages.

Anonymous, an honest User-Agent, no cookies.  Only pages robots.txt leaves open are asked for: the catalogue by
weekday, ranking, or genre, one list page per work (never ``page=1``, never the site's search) and the viewer.
A work that asks for an age check is left to the site.  Pictures need the Referer of the page they belong to,
as in any browser.
"""
from __future__ import annotations

from collections import OrderedDict
import html
import json
import re
import threading
import time
from urllib.parse import quote, urljoin, urlsplit

from .comic_mangadex import MAX_TRANSIENT_RETRY_WAIT, Http, Limiter, parse_retry_after
from .comic_models import (
    MAX_PAGES,
    Cancel,
    Chapter,
    ChapterPage,
    ComicDetail,
    ComicError,
    ComicItem,
    ComicPage,
    PageRef,
    check_image,
    natural_key,
    stop_if,
)

SITE = "https://www.webtoons.com"
MOBILE_SITE = "https://m.webtoons.com"
ROOT = f"{SITE}/zh-hant"
MOBILE_ROOT = f"{MOBILE_SITE}/zh-hant"
REFERER = f"{SITE}/"
ALLOWED_WEB_HOSTS = frozenset({"www.webtoons.com", "m.webtoons.com"})
IMAGE_HOSTS = frozenset({
    "webtoon-phinf.pstatic.net",
    "swebtoon-phinf.pstatic.net",
    "mwebtoon-phinf.pstatic.net",
})
DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
RANKINGS = (
    ("popular", "人气榜"),
    ("trending", "热门榜"),
)
GENRES = (
    ("fantasy", "奇幻冒险"),
    ("romance", "爱情"),
    ("action", "动作"),
    ("drama", "剧情"),
    ("thriller", "惊悚"),
    ("school", "校园"),
    ("martial_arts", "武侠"),
    ("comedy", "搞笑"),
    ("slice_of_life", "日常"),
    ("mystery", "悬疑推理"),
    ("horror", "恐怖"),
    ("time_slip", "穿越转生"),
    ("western_palace", "欧式宫廷"),
    ("local", "原创作品"),
)
GENRE_LABELS: dict[str, str] = dict(GENRES)
_GENRE_CODE_LABELS: dict[str, str] = {
    "FANTASY": "奇幻冒险",
    "ROMANCE": "爱情",
    "ROMANCE_M": "大人系",
    "ACTION": "动作",
    "DRAMA": "剧情",
    "THRILLER": "惊悚",
    "SCHOOL": "校园",
    "MARTIAL_ARTS": "武侠",
    "COMEDY": "搞笑",
    "SLICE_OF_LIFE": "日常",
    "MYSTERY": "悬疑推理",
    "HORROR": "恐怖",
    "TIME_SLIP": "穿越转生",
    "WESTERN_PALACE": "欧式宫廷",
    "EASTERN_PALACE": "古代宫廷",
    "LOCAL": "原创作品",
    "SHONEN": "少年",
    "HEARTWARMING": "疗愈",
    "CITY_OFFICE": "现代职场",
    "ADAPTATION": "影视化",
}
CATEGORIES = (
    ("today", "今日更新"),
    *RANKINGS,
    *zip(DAYS, ("周一", "周二", "周三", "周四", "周五", "周六", "周日")),
    ("complete", "已完结"),
    *GENRES,
)
PAGE = 48
CHAPTERS = 100
TTL = 3600
MAX_HTML = 4 << 20
MAX_IMAGE = 16 << 20
_TRANSIENT_GATEWAY_STATUSES = frozenset({502, 503, 504})

_ID = re.compile(r"([a-z0-9_-]{1,40})/([A-Za-z0-9_-]{1,160})/([0-9]{1,9})")
_CHAPTER = re.compile(r"([a-z0-9_-]{1,40}/[A-Za-z0-9_-]{1,160}/[0-9]{1,9})#([0-9]{1,6})")
_LINK = re.compile(
    r'<a\b[^>]*?\bhref=["\'](?:https://(?:www|m)\.webtoons\.com)?/zh-hant/'
    r'([a-z0-9_-]{1,40})/([A-Za-z0-9_-]{1,160})/list\?title_no=([0-9]{1,9})(?:&amp;[^"\']*|&[^"\']*)?["\'][^>]*>',
    re.IGNORECASE,
)
_ATTR = re.compile(r'([A-Za-z_:][-A-Za-z0-9_:.]*)\s*=\s*(?:"([^"]*)"|\'([^\']*)\')')
_IMG_TAG = re.compile(r"<img\b[^>]*>", re.IGNORECASE)
_META_TAG = re.compile(r"<meta\b[^>]*>", re.IGNORECASE)
_TITLE = re.compile(
    r"<(?P<tag>strong|p|span|h[2-4])\b[^>]*?\bclass=[\"'][^\"']*\b(?:title|subj)\b[^\"']*[\"'][^>]*>"
    r"(.*?)</(?P=tag)>",
    re.IGNORECASE | re.DOTALL,
)
_GENRE = re.compile(
    r"<(?P<tag>div|span|p|em)\b[^>]*?\bclass=[\"'][^\"']*\bgenre\b[^\"']*[\"'][^>]*>(.*?)</(?P=tag)>",
    re.IGNORECASE | re.DOTALL,
)
_CARD_AUTHOR = re.compile(
    r"<(?P<tag>div|span|p)\b[^>]*?\bclass=[\"'][^\"']*\bauthor\b[^\"']*[\"'][^>]*>(.*?)</(?P=tag)>",
    re.IGNORECASE | re.DOTALL,
)
_EPISODE = re.compile(r'data-episode-no=["\']([0-9]{1,6})["\']', re.IGNORECASE)
_EPISODE_HREF = re.compile(
    r'<a\b[^>]*?\bhref=["\'][^"\']*?(?:[?&]|&amp;)episode_no=([0-9]{1,6})(?:&amp;[^"\']*|&[^"\']*)?["\'][^>]*>(.*?)</a>',
    re.IGNORECASE | re.DOTALL,
)
_EPISODE_JSON_MAX = re.compile(r'"(?:lastEpisodeNo|totalEpisodeCount)"\s*:\s*([0-9]{1,6})')
_NAME_INNER = re.compile(
    r'<span\b[^>]*?\bclass=["\'][^"\']*\bsubj\b[^"\']*["\'][^>]*>\s*<span>(.*?)</span>',
    re.IGNORECASE | re.DOTALL,
)
_NAME_FALLBACK = re.compile(
    r'<(?P<tag>span|p|strong)\b[^>]*?\bclass=["\'][^"\']*\b(?:subj|sub_title|episode_title)\b[^"\']*["\'][^>]*>'
    r"(.*?)</(?P=tag)>",
    re.IGNORECASE | re.DOTALL,
)
_VIEWER_CONTAINER_OPEN = re.compile(
    r'<div\b[^>]*?\bid=["\'](?:_imageList|toonLayer)["\'][^>]*>',
    re.IGNORECASE,
)
_DIV_TOKEN = re.compile(r"<(/?)div\b[^>]*>", re.IGNORECASE)
_H1_SUBJ = re.compile(
    r'<h1\b[^>]*?\bclass=["\'][^"\']*\bsubj\b[^"\']*["\'][^>]*>(.*?)</h1>',
    re.IGNORECASE | re.DOTALL,
)
_SUMMARY = re.compile(
    r'<p\b[^>]*?\bclass=["\'][^"\']*\bsummary\b[^"\']*["\'][^>]*>(.*?)</p>',
    re.IGNORECASE | re.DOTALL,
)
_DETAIL_GENRE = re.compile(
    r'<h2\b[^>]*?\bclass=["\'][^"\']*\bgenre\b[^"\']*["\'][^>]*>(.*?)</h2>',
    re.IGNORECASE | re.DOTALL,
)
_JSON_TAG_LIST = re.compile(r'"tagList"\s*:\s*(\[[^\]]{0,1200}\])')
_JSON_AUTHORS = re.compile(r'"authors"\s*:\s*(\[[^\]]{0,4000}\])')
_LOWRES_COVER_TYPE = re.compile(
    r"([?&]type=)(?:crop[0-9_]+|q[1-8][0-9]|a[0-9]+|f[0-9_]+)(?=&|$)",
    re.IGNORECASE,
)
_VIEWER_IMAGE_CLASSES = frozenset({"_images", "_toon_img", "toon_image"})

_MORE = str.maketrans(
    "獵騎專屬復仇離婚結契約總裁師醫藥陰陽鬼惡異驚懼戰爭將軍婦業護雲燈籠區獸寵養約錢財賣買選擇條輕鬆臉頭髮變術優雅麗廢棄勇經紀藝員導練習題級階層塵極點線圖幻覺窩級數話這個們說誰讓給為從來現場讀書寫畫夢傷實與後",
    "猎骑专属复仇离婚结契约总裁师医药阴阳鬼恶异惊惧战争将军妇业护云灯笼区兽宠养约钱财卖买选择条轻松脸头发变术优雅丽废弃勇经纪艺员导练习题级阶层尘极点线图幻觉窝级数话这个们说谁让给为从来现场读书写画梦伤实与后",
)


def fold(text: str) -> str:
    from .cinema_models import fold_trad_to_simp
    from .live_epg import _TRAD_TO_SIMP             # (loaded when somebody searches)

    return "".join(fold_trad_to_simp(text).translate(_TRAD_TO_SIMP).translate(_MORE).casefold().split())


def _clean(text: str, limit: int = 200) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]*>", " ", text)).split())[:limit]


def _attrs(tag: str) -> dict[str, str]:
    return {m.group(1).lower(): (m.group(2) if m.group(2) is not None else m.group(3) or "") for m in _ATTR.finditer(tag)}


def _meta(page: str, name: str, limit: int = 4000) -> str:
    want = name.lower()
    for m in _META_TAG.finditer(page):
        attrs = _attrs(m.group(0))
        if attrs.get("property", "").lower() == want or attrs.get("name", "").lower() == want:
            if "content" in attrs:
                return html.unescape(attrs["content"]).strip()[:limit]
    return ""


def _image_url(value: str) -> str:
    url = quote(html.unescape(value).strip(), safe=":/?&=%@,;!*'()+~")       # (some names hold spaces)
    parts = urlsplit(url)
    try:
        port = parts.port
    except ValueError:
        return ""
    ok = (
        parts.scheme == "https"
        and parts.hostname in IMAGE_HOSTS
        and port in (None, 443)
        and parts.username is None
        and url.isascii()
    )
    return url if ok else ""


def crisp_cover_url(value: str) -> str:
    """Validate a WEBTOON cover URL and upgrade cropped/low-res thumbnail parameters to crisp ``type=q90``."""
    url = _image_url(value)
    if not url:
        return ""
    return _LOWRES_COVER_TYPE.sub(r"\1q90", url)


def cdn_referer_for(page_or_url: str = "") -> str:
    """Return a validated WEBTOON ``Referer`` header value required by ``pstatic.net`` image CDNs."""
    candidate = page_or_url.strip()
    if "<meta" in candidate or "<html" in candidate:
        candidate = _meta(candidate, "og:url", 500)
    if candidate:
        parts = urlsplit(candidate)
        if parts.scheme == "https" and parts.hostname in ALLOWED_WEB_HOSTS and parts.username is None:
            return f"https://{parts.hostname}/"
    return REFERER


def _is_placeholder_img(url: str) -> bool:
    low = url.lower()
    return not low or "bg_transparency" in low or low.startswith("data:")


def _card_cover(block: str) -> str:
    for m in _IMG_TAG.finditer(block):
        attrs = _attrs(m.group(0))
        for key in ("data-lazy-src", "data-src", "src"):
            raw = attrs.get(key, "")
            if raw and not _is_placeholder_img(raw):
                return crisp_cover_url(raw)
    return ""


def _card_alt(block: str) -> str:
    for m in _IMG_TAG.finditer(block):
        alt = _clean(_attrs(m.group(0)).get("alt", ""), 200)
        if alt and alt.lower() not in ("image", "thumbnail"):
            return alt
    return ""


def _extract_viewer_container(page: str) -> str:
    """Return balanced inner HTML of ``#_imageList`` or ``#toonLayer`` without truncating on nested ``<div>``s."""
    m = _VIEWER_CONTAINER_OPEN.search(page)
    if m is None:
        return ""
    start = m.end()
    depth = 1
    for tok in _DIV_TOKEN.finditer(page, start):
        if tok.group(1) == "/":
            depth -= 1
            if depth == 0:
                return page[start:tok.start()]
        elif not tok.group(0).rstrip().endswith("/>"):
            depth += 1
    return page[start:]


def _extract_viewer_images(page: str) -> list[str]:
    urls: list[str] = []
    for m in _IMG_TAG.finditer(page):
        attrs = _attrs(m.group(0))
        classes = set(attrs.get("class", "").split())
        if not (classes & _VIEWER_IMAGE_CLASSES):
            continue
        for key in ("data-url", "data-src", "src"):
            raw = attrs.get(key, "")
            if raw and not _is_placeholder_img(raw):
                checked = _image_url(raw)
                if checked:
                    urls.append(checked)
                break
    if not urls:
        container_html = _extract_viewer_container(page)
        if container_html:
            for m in _IMG_TAG.finditer(container_html):
                attrs = _attrs(m.group(0))
                classes = set(attrs.get("class", "").split())
                if "_thumbnailImages" in classes or "_thumbnailCheckVisible" in classes:
                    continue
                for key in ("data-url", "data-src", "src"):
                    raw = attrs.get(key, "")
                    if raw and not _is_placeholder_img(raw):
                        checked = _image_url(raw)
                        if checked:
                            urls.append(checked)
                        break
    return urls[:MAX_PAGES]


class WebtoonSource:
    key = "webtoon"
    title = "WEBTOON"
    online = True
    reading = "strip"

    def __init__(
        self,
        proxy_getter=lambda: None,
        *,
        http=None,
        clock=time.monotonic,
        wall=time.time,
        sleep=time.sleep,
        weekday=None,
        retries: int | None = None,
        fallback: bool | None = None,
    ):
        self._custom_http = http is not None
        self._http = http or Http(proxy_getter)
        self._clock = clock
        self._wall = wall
        self._sleep = sleep
        self._weekday = weekday or (lambda: time.localtime().tm_wday)
        self._limit = Limiter(clock, sleep)
        self._lock = threading.Lock()
        self._blocked_until = 0.0
        self._shelves: dict[str, tuple[float, list[ComicItem]]] = {}
        self._works: OrderedDict[str, tuple[float, str]] = OrderedDict()
        self._images: OrderedDict[str, list[str]] = OrderedDict()
        self.category = "today"
        self.max_retries: int = 2 if retries is None else max(0, int(retries))
        self._explicit_retries = retries is not None
        self._weekday_fallback = (not self._custom_http) if fallback is None else bool(fallback)

    def close(self) -> None:
        if not self._custom_http:
            closer = getattr(self._http, "close", None)
            if callable(closer):
                closer()

    # ---------------------------------------------------------------- pages
    def _sleep_cancel(self, seconds: float, cancel: Cancel | None) -> None:
        end = self._clock() + max(0.0, seconds)
        while True:
            stop_if(cancel)
            left = end - self._clock()
            if left <= 0:
                return
            self._sleep(min(left, 0.1))

    def _check_block(self) -> None:
        with self._lock:
            left = self._blocked_until - self._clock()
        if left > 0:
            raise ComicError(f"WEBTOON 暂时限制访问，请 {max(1, int(left // 60) + 1)} 分钟后再试", "limited")

    def _answer(self, status: int, wait: float | None = None) -> None:
        if status in (403, 429):
            duration = 600.0 if (status == 403 or wait is None) else min(3600.0, max(5.0, wait))
            with self._lock:
                self._blocked_until = max(self._blocked_until, self._clock() + duration)
            self._check_block()

    def _is_retryable_status(self, status: int) -> bool:
        if status in _TRANSIENT_GATEWAY_STATUSES:
            return True
        return status == 500 and (not self._custom_http or self._explicit_retries)

    def _request_with_retry(
        self,
        url: str,
        *,
        max_bytes: int,
        cancel: Cancel,
        timeout: float = 30.0,
        referer: str = "",
        pace: bool = True,
    ) -> tuple[int, dict, bytes]:
        attempts = 1 + self.max_retries
        for attempt in range(attempts):
            self._check_block()
            if pace:
                self._limit.wait(cancel)
            try:
                status, headers, body = self._http(
                    "GET",
                    url,
                    max_bytes=max_bytes,
                    cancel=cancel,
                    timeout=timeout,
                    referer=referer,
                )
            except ComicError as e:
                if e.kind == "network" and (not self._custom_http or self._explicit_retries) and attempt + 1 < attempts:
                    self._sleep_cancel(0.4 * (attempt + 1), cancel)
                    continue
                raise
            if status == 429:
                wait = parse_retry_after(headers, self._wall())
                if wait is not None and wait <= MAX_TRANSIENT_RETRY_WAIT and attempt + 1 < attempts:
                    self._sleep_cancel(max(0.25, wait), cancel)
                    continue
                self._answer(status, wait)
            if self._is_retryable_status(status) and attempt + 1 < attempts:
                self._sleep_cancel(0.4 * (attempt + 1), cancel)
                continue
            return status, headers, body
        raise ComicError("WEBTOON 暂时不可用，可稍后重试")

    def _page(self, url: str, cancel: Cancel) -> str:
        for _hop in range(3):
            status, headers, body = self._request_with_retry(url, max_bytes=MAX_HTML, cancel=cancel, pace=True)
            self._answer(status)
            if status in (301, 302, 303, 307, 308):
                target = urljoin(url, headers.get("location", ""))
                parts = urlsplit(target)
                low_path = parts.path.lower()
                if "agegate" in low_path or "login" in low_path:
                    raise ComicError("这部作品需要在原站确认年龄或登录，请到原站看", "external")
                if (
                    parts.scheme != "https"
                    or parts.netloc not in ALLOWED_WEB_HOSTS
                    or not parts.path.startswith("/zh-hant/")
                ):
                    raise ComicError("WEBTOON 把这一页转到了别处，未打开", "unsafe")
                url = quote(target, safe=":/?&=%#")
                continue
            if status == 404:
                raise ComicError("WEBTOON 上没有这一项", "missing")
            if status != 200:
                raise ComicError(f"WEBTOON 暂时不可用（{status}），可稍后重试")
            return body.decode("utf-8", "replace")
        raise ComicError("WEBTOON 的页面一直在跳转，未打开")

    def _parse_cards(self, page: str, *, genre_hint: str = "") -> list[ComicItem]:
        found: dict[str, ComicItem] = {}
        marks = list(_LINK.finditer(page))
        prev_end = 0
        for m, following in zip(marks, [*marks[1:], None]):
            li_start = page.rfind("<li", prev_end, m.start())
            start = li_start if li_start >= 0 else m.start()
            end = following.start() if following else min(len(page), m.start() + 4000)
            block = page[start:end]
            prev_end = m.end()
            low_block = block.lower()
            if (
                'unsuitable-for-children="true"' in low_block
                or "unsuitable-for-children='true'" in low_block
                or 'data-age-gate="true"' in low_block
            ):
                continue
            a_attrs = _attrs(m.group(0))
            title_m = _TITLE.search(block)
            if title_m is not None:
                title = _clean(title_m.group(2)) or "未命名"
            else:
                fallback_title = _clean(a_attrs.get("data-title", ""), 200) or _card_alt(block)
                if not fallback_title:
                    continue
                title = fallback_title
            cover = _card_cover(block)
            genre_m = _GENRE.search(block)
            if genre_m is not None:
                subtitle = _clean(genre_m.group(2), 20)
            else:
                author_m = _CARD_AUTHOR.search(block)
                raw_code = (a_attrs.get("data-genre") or a_attrs.get("data-genre-code") or "").strip().upper()
                subtitle = (
                    _GENRE_CODE_LABELS.get(raw_code, "")
                    or genre_hint
                    or (_clean(author_m.group(2), 20) if author_m else "")
                )
            slug_genre = m.group(1).lower()
            work_id = f"{slug_genre}/{m.group(2)}/{m.group(3)}"
            found.setdefault(m.group(3), ComicItem(self.key, work_id, title, cover, subtitle))
        return list(found.values())[:3000]

    def _category_urls(self, day: str) -> tuple[list[str], str]:
        if day in (*DAYS, "complete"):
            urls = [f"{ROOT}/originals/{day}"]
            if self._weekday_fallback:
                urls.extend([f"{ROOT}/originals", f"{MOBILE_ROOT}/originals/{day}"])
            return urls, ""
        if day == "popular":
            return [
                f"{ROOT}/ranking/popular",
                f"{ROOT}/ranking",
                f"{ROOT}/ranking/trending",
                f"{MOBILE_ROOT}/ranking",
                f"{ROOT}/originals",
            ], ""
        if day == "trending":
            return [
                f"{ROOT}/ranking/trending",
                f"{ROOT}/ranking",
                f"{ROOT}/ranking/popular",
                f"{MOBILE_ROOT}/ranking",
            ], ""
        if day in GENRE_LABELS:
            return [
                f"{ROOT}/genres/{day}",
                f"{ROOT}/genres",
                f"{MOBILE_ROOT}/genres/{day}",
                f"{ROOT}/ranking/popular",
            ], GENRE_LABELS[day]
        raise ComicError("没有这个分类", "missing")

    def _shelf(self, category: str, cancel: Cancel) -> list[ComicItem]:
        day = DAYS[self._weekday()] if category == "today" else category
        urls, genre_hint = self._category_urls(day)
        with self._lock:
            known = self._shelves.get(day)
        if known is not None and self._clock() - known[0] < TTL:
            return known[1]
        last_error: ComicError | None = None
        for idx, url in enumerate(urls):
            stop_if(cancel)
            try:
                raw_page = self._page(url, cancel)
            except ComicError as e:
                if e.kind in ("cancelled", "limited", "unsafe"):
                    raise
                last_error = e
                continue
            items = self._parse_cards(raw_page, genre_hint=genre_hint if idx == 0 else "")
            if day in GENRE_LABELS and idx > 0 and url.endswith("/genres") and items:
                slug_prefix = day.replace("_", "-")
                filtered = [
                    it for it in items
                    if it.id.startswith((f"{day}/", f"{slug_prefix}/")) or it.subtitle == genre_hint
                ]
                if filtered:
                    items = filtered
            if items:
                with self._lock:
                    self._shelves[day] = (self._clock(), items)
                return items
            last_error = ComicError("WEBTOON 的页面变了，暂时读不出作品")
        raise last_error or ComicError("WEBTOON 的页面变了，暂时读不出作品")

    # ---------------------------------------------------------------- ComicSource
    def search(self, query: str, page: int, cancel: Cancel) -> ComicPage:
        """Words are looked up in the catalogue itself: the site's search is closed to programs."""
        words = fold(query)
        if not words:
            items = self._shelf(self.category, cancel)
        else:
            every: dict[str, ComicItem] = {}
            for day in (*DAYS, "complete"):
                stop_if(cancel)
                for i in self._shelf(day, cancel):
                    every.setdefault(i.id, i)
            with self._lock:
                extra_shelves = [rows for key, (ts, rows) in self._shelves.items()
                                 if key not in (*DAYS, "complete") and self._clock() - ts < TTL]
            for rows in extra_shelves:
                for i in rows:
                    every.setdefault(i.id, i)
            title_hits = [i for i in every.values() if words in fold(i.title)]
            sub_hits = (
                [i for i in every.values() if i.id not in {x.id for x in title_hits} and words in fold(i.subtitle)]
                if len(words) >= 2
                else []
            )
            items = sorted(title_hits, key=lambda i: (len(i.title), natural_key(i.title))) + sorted(
                sub_hits, key=lambda i: (len(i.title), natural_key(i.title))
            )
        page = max(1, int(page))
        start = (page - 1) * PAGE
        return ComicPage(items[start:start + PAGE], page, start + PAGE < len(items), len(items))

    def _work(self, comic_id: str, cancel: Cancel) -> str:
        m = _ID.fullmatch(comic_id) if isinstance(comic_id, str) else None
        if m is None:
            raise ComicError("编号无效", "missing")
        with self._lock:
            known = self._works.get(comic_id)
        if known is not None and self._clock() - known[0] < 300:
            return known[1]
        primary = f"{ROOT}/{m.group(1)}/{m.group(2)}/list?title_no={m.group(3)}"
        candidates = [primary, f"{MOBILE_ROOT}/{m.group(1)}/{m.group(2)}/list?title_no={m.group(3)}"] if self._weekday_fallback else [primary]
        page = ""
        last_err: ComicError | None = None
        for url in candidates:
            try:
                page = self._page(url, cancel)
                break
            except ComicError as e:
                if e.kind in ("cancelled", "limited", "unsafe", "missing", "external"):
                    raise
                last_err = e
        if not page:
            raise last_err or ComicError("WEBTOON 暂时不可用，可稍后重试")
        with self._lock:
            self._works[comic_id] = (self._clock(), page)
            while len(self._works) > 8:
                self._works.popitem(last=False)
        return page

    @staticmethod
    def _extract_detail_authors(page: str) -> tuple[str, ...]:
        meta_authors = tuple(a.strip() for a in _meta(page, "com-linewebtoon:webtoon:author", 200).split("/") if a.strip())
        if meta_authors:
            return meta_authors
        jm = _JSON_AUTHORS.search(page)
        if jm is not None:
            try:
                parsed = json.loads(jm.group(1))
                names = tuple(_clean(str(row.get("name", "")), 80) for row in parsed if isinstance(row, dict) and _clean(str(row.get("name", "")), 80))
                if names:
                    return names
            except (ValueError, TypeError):
                pass
        return ()

    @staticmethod
    def _extract_detail_tags(page: str) -> tuple[str, ...]:
        tags: list[str] = []
        gm = _DETAIL_GENRE.search(page)
        if gm is not None:
            g_text = _clean(gm.group(1), 40)
            if g_text:
                tags.append(g_text)
        tm = _JSON_TAG_LIST.search(page)
        if tm is not None:
            try:
                parsed = json.loads(tm.group(1))
                for raw in parsed:
                    if isinstance(raw, str):
                        cleaned = _clean(raw, 40)
                        if cleaned and cleaned not in tags:
                            tags.append(cleaned)
            except (ValueError, TypeError):
                pass
        return tuple(tags[:12])

    def detail(self, comic_id: str, cancel: Cancel) -> ComicDetail:
        page = self._work(comic_id, cancel)
        raw_title = " ".join(_meta(page, "og:title", 200).split())
        if not raw_title:
            h1 = _H1_SUBJ.search(page)
            raw_title = _clean(h1.group(1), 200) if h1 else ""
        cover = crisp_cover_url(_meta(page, "og:image", 500))
        desc = _meta(page, "og:description") or _meta(page, "description")
        if not desc:
            sm = _SUMMARY.search(page)
            desc = _clean(sm.group(1), 4000) if sm else ""
        item = ComicItem(self.key, comic_id, raw_title or "未命名", cover)
        authors = self._extract_detail_authors(page)
        tags = self._extract_detail_tags(page)
        return ComicDetail(item, desc, authors, tags, self.page_url(comic_id))

    @staticmethod
    def page_url(comic_id: str) -> str:
        genre, name, number = comic_id.split("/")
        return f"{ROOT}/{genre}/{name}/list?title_no={number}"

    def chapters(self, comic_id: str, page: int, cancel: Cancel) -> ChapterPage:
        """The first list page names the newest episodes; the older ones are numbered from 1."""
        text = self._work(comic_id, cancel)
        names: dict[int, str] = {}
        marks = list(_EPISODE.finditer(text))
        for m, following in zip(marks, [*marks[1:], None]):
            snippet = text[m.start():following.start() if following else m.start() + 3000]
            name_m = _NAME_INNER.search(snippet)
            raw_name = name_m.group(1) if name_m is not None else ""
            if not raw_name:
                fb = _NAME_FALLBACK.search(snippet)
                raw_name = fb.group(2) if fb is not None else ""
            names[int(m.group(1))] = _clean(raw_name, 120) if raw_name else (_card_alt(snippet)[:120] if not name_m else "")
        if not names:
            for hm in _EPISODE_HREF.finditer(text):
                ep_no = int(hm.group(1))
                inner = hm.group(2)
                fb = _NAME_FALLBACK.search(inner)
                ep_title = _clean(fb.group(2), 120) if fb is not None else _card_alt(inner)[:120]
                names.setdefault(ep_no, ep_title)
        json_max = max((int(m.group(1)) for m in _EPISODE_JSON_MAX.finditer(text)), default=0)
        last = min(max(max(names, default=0), json_max), 20_000)
        page = max(1, int(page))
        start = (page - 1) * CHAPTERS + 1
        numbers = range(start, min(start + CHAPTERS, last + 1))
        out = [Chapter(f"{comic_id}#{n}", names.get(n) or f"第 {n} 话", str(n), "zh-hk", "", 0) for n in numbers]
        return ChapterPage(out, page, start + CHAPTERS <= last, last)

    @staticmethod
    def _viewer(chapter_id: str) -> str:
        m = _CHAPTER.fullmatch(chapter_id) if isinstance(chapter_id, str) else None
        if m is None:
            raise ComicError("编号无效", "missing")
        genre, name, number = m.group(1).split("/")
        return f"{ROOT}/{genre}/{name}/ep/viewer?title_no={number}&episode_no={m.group(2)}"

    def _urls(self, chapter_id: str, cancel: Cancel) -> list[str]:
        url = self._viewer(chapter_id)
        with self._lock:
            known = self._images.get(chapter_id)
        if known is not None:
            return known
        urls = _extract_viewer_images(self._page(url, cancel))
        with self._lock:
            self._images[chapter_id] = urls
            while len(self._images) > 8:
                self._images.popitem(last=False)
        return urls

    def pages(self, chapter_id: str, cancel: Cancel) -> list[PageRef]:
        urls = self._urls(chapter_id, cancel)
        if not urls:
            with self._lock:
                self._images.pop(chapter_id, None)
            raise ComicError("这一话不能在这里看，可到原站看", "external")
        return [PageRef(chapter_id, i, "") for i in range(len(urls))]

    @staticmethod
    def image_headers(viewer_or_page: str = "") -> dict[str, str]:
        """Mandatory headers (including ``Referer``) required by WEBTOON image CDNs."""
        return {"Referer": cdn_referer_for(viewer_or_page)}

    def _fetch(self, url: str, limit: int, cancel: Cancel) -> bytes:
        status, headers, body = self._request_with_retry(
            url,
            max_bytes=limit,
            cancel=cancel,
            timeout=60,
            referer=REFERER,
            pace=False,
        )
        if status == 429:
            self._answer(status, parse_retry_after(headers, self._wall()))
        elif status == 403:
            wait = parse_retry_after(headers, self._wall())
            if wait is not None:
                self._answer(status, wait)
        if status != 200:
            raise ComicError("这页暂时取不到，可重试")
        check_image(body)
        return body

    def read(self, page: PageRef, cancel: Cancel) -> bytes:
        urls = self._urls(page.chapter_id, cancel)
        if not 0 <= page.index < len(urls):
            raise ComicError("找不到这一页", "missing")
        return self._fetch(urls[page.index], MAX_IMAGE, cancel)

    def cover(self, url: str, cancel: Cancel) -> bytes:
        crisp = crisp_cover_url(url)
        if not crisp:
            raise ComicError("没有封面", "missing")
        raw_valid = _image_url(url)
        candidates = [crisp] if crisp == raw_valid else [crisp, raw_valid]
        for candidate in candidates:
            try:
                return self._fetch(candidate, 4 << 20, cancel)
            except ComicError as e:
                if e.kind in ("cancelled", "limited", "unsafe") or candidate == candidates[-1]:
                    raise
        raise ComicError("没有封面", "missing")
