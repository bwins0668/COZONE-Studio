"""MangaDex as a comic source (v1.0): anonymous, public API only, inside its published rules.

https://api.mangadex.org/docs/ : an honest User-Agent, no Via header, credit for MangaDex and the groups, ~5 requests a
second, 40 a minute for /at-home/server, a base URL that is good for 15 minutes, and one report per picture that
came from a host outside mangadex.org.  No cookies and no login are ever sent.  Importing this module and building
the source does no network work.
"""
from __future__ import annotations

from collections import OrderedDict, deque
import json
import re
import threading
import time
from typing import Callable
from urllib.parse import urlencode, urlsplit

from .. import __version__
from .comic_models import (
    Cancel,
    Chapter,
    ChapterPage,
    ComicDetail,
    ComicError,
    ComicItem,
    ComicPage,
    PageRef,
    check_image,
    stop_if,
)

API = "https://api.mangadex.org"
COVERS = "https://uploads.mangadex.org/covers"
SITE = "https://mangadex.org"
REPORT = "https://api.mangadex.network/report"
USER_AGENT = f"COZONE/{__version__}"
PAGE = 24
CHAPTERS = 100
MAX_JSON = 4 << 20
MAX_COVER = 4 << 20
MAX_PAGE_BYTES = 32 << 20
BASE_TTL = 14 * 60
TRANSIENT_STATUSES = frozenset({500, 502, 503, 504})
MAX_TRANSIENT_RETRY_WAIT = 5.0
LANGUAGES = ("zh", "zh-hk", "en")
CHINESE_LOCALES = ("zh", "zh-hans", "zh-cn", "zh-hk", "zh-hant", "zh-tw")
RATINGS = ("safe", "suggestive")
MORE_RATINGS = ("erotica", "pornographic")
#: 'Loli' and 'Shota': left out at every rating, in the query and again in the answer.
BLOCKED_TAGS = frozenset({"2d1f5d56-a1e5-4d0d-a961-2193588b08ec", "ddefd648-5140-4e5f-ba18-4eca4071d19b"})
ONLY_HERE = (("includeExternalUrl", "0"), ("includeEmptyPages", "0"), ("includeUnavailable", "0"))
WEBTOON_CDN_HOSTS = frozenset({
    "webtoon-phinf.pstatic.net",
    "swebtoon-phinf.pstatic.net",
    "mwebtoon-phinf.pstatic.net",
})
WEBTOON_DEFAULT_REFERER = "https://www.webtoons.com/"

#: Verified MangaDex tag UUIDs (/manga/tag) for category discovery and fallback.
GENRE_TAGS: dict[str, tuple[str, str]] = {
    "action": ("动作", "391b0423-d847-456f-aff0-8b0cfc03066b"),
    "adventure": ("冒险", "87cc87cd-a395-47af-b27a-93258283bbc6"),
    "comedy": ("搞笑", "4d32cc48-9f00-4cca-9b5a-a839f0764984"),
    "drama": ("剧情", "b9af3a63-f058-46de-a9a0-e0c13906197a"),
    "fantasy": ("奇幻", "cdc58593-87dd-415e-bbc0-2ec27bf404cc"),
    "romance": ("恋爱", "423e2eae-a7a2-4a8b-ac03-a8351462d71d"),
    "scifi": ("科幻", "256c8bd9-4904-4360-bf4f-508a76d67183"),
    "slice_of_life": ("日常", "e5301a23-ebd9-49dd-a0cb-2add944c7fe9"),
    "mystery": ("悬疑", "ee968100-4191-4968-93d3-f82d72be7e46"),
    "thriller": ("惊悚", "07251805-a27e-4d59-b488-f0bfbec15168"),
    "horror": ("恐怖", "cdad7e68-1419-41dd-bdce-27753074a640"),
    "historical": ("历史", "33771934-028e-4cb3-8744-691e866a923e"),
    "sports": ("运动", "69964a64-2f90-4d33-beeb-f3ed2875eb4c"),
    "isekai": ("异世界", "ace04997-f6bd-436e-b261-779182193d3d"),
    "martial_arts": ("武侠格斗", "799c202e-7daa-44eb-9cf7-8a3c0441531e"),
    "school_life": ("校园", "caaa44eb-cd40-4177-b930-79d3ef2afe87"),
    "psychological": ("心理", "3b60b75c-a2d7-4860-ab56-05f391bb889c"),
    "mecha": ("机甲", "50880a9d-5440-4732-9afb-8f457127e836"),
}
CATEGORIES: tuple[tuple[str, str], ...] = (
    ("latest", "最新更新"),
    ("popular", "热门关注"),
    ("rating", "高分评价"),
    *((k, label) for k, (label, _uid) in GENRE_TAGS.items()),
)

_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_FILE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}")
_HASH = re.compile(r"[0-9a-f]{16,64}")
_COVER_PATH = re.compile(r"^/covers/([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})/([A-Za-z0-9][A-Za-z0-9._-]{0,210})$")


def _uuid(value) -> str:
    if not isinstance(value, str) or not _UUID.fullmatch(value):
        raise ComicError("编号无效", "missing")
    return value


def _text(value, limit: int = 300) -> str:
    return " ".join(value.split())[:limit] if isinstance(value, str) else ""


def _dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _list(value) -> list:
    return value if isinstance(value, list) else []


def parse_retry_after(headers: dict, wall_now: float) -> float | None:
    """Extract wait duration in seconds from HTTP ``Retry-After`` or ``X-RateLimit-Retry-After`` headers."""
    if not isinstance(headers, dict):
        return None
    raw_std = str(headers.get("retry-after", "")).strip()
    if raw_std:
        try:
            val = float(raw_std)
            return max(0.0, val - wall_now if val > 1_000_000_000 else val)
        except ValueError:
            pass
    raw_md = str(headers.get("x-ratelimit-retry-after", "")).strip()
    if raw_md:
        try:
            val = float(raw_md)
            return max(0.0, val - wall_now)
        except ValueError:
            pass
    return None


def crisp_cover_url(url: str) -> str:
    """Return a validated crisp ``.512.jpg`` MangaDex cover URL, or ``""`` if ``url`` is not a MangaDex cover."""
    if not isinstance(url, str) or not url.startswith(COVERS + "/"):
        return ""
    parts = urlsplit(url)
    if (
        parts.scheme != "https"
        or parts.hostname != "uploads.mangadex.org"
        or parts.port not in (None, 443)
        or parts.username is not None
        or parts.query
        or parts.fragment
    ):
        return ""
    m = _COVER_PATH.fullmatch(parts.path)
    if m is None or ".." in m.group(2):
        return ""
    comic_id, filename = m.group(1), m.group(2)
    if filename.endswith(".512.jpg"):
        return f"{COVERS}/{comic_id}/{filename}"
    if filename.endswith(".256.jpg"):
        return f"{COVERS}/{comic_id}/{filename[:-8]}.512.jpg"
    return f"{COVERS}/{comic_id}/{filename}.512.jpg"


class Http:
    """One public-only HTTPS exchange: numeric dialing, no redirects, no cookies, no environment proxies."""

    def __init__(self, proxy_getter: Callable[[], str | None] = lambda: None):
        self._proxy_getter = proxy_getter
        self._lock = threading.Lock()
        self._session = None
        self._proxy: str | None = None

    def _get(self):
        from http.cookiejar import DefaultCookiePolicy

        from requests.adapters import HTTPAdapter

        from .cinema_proxy import _PublicHTTPAdapter, _PublicProxiedSession, _PublicSession

        proxy = self._proxy_getter() or None
        old_session = None
        with self._lock:
            if self._session is None or proxy != self._proxy:
                s = _PublicProxiedSession(proxy) if proxy else _PublicSession()
                s.trust_env = False
                s.mount("https://", (HTTPAdapter if proxy else _PublicHTTPAdapter)(pool_connections=8, pool_maxsize=8))
                s.cookies.set_policy(DefaultCookiePolicy(allowed_domains=[]))
                s.headers.clear()
                old_session = self._session
                self._session, self._proxy = s, proxy
            session = self._session
        if old_session is not None:
            try:
                old_session.close()
            except Exception:  # noqa: BLE001
                pass
        return session

    def close(self) -> None:
        with self._lock:
            sess, self._session = self._session, None
            self._proxy = None
        if sess is not None:
            try:
                sess.close()
            except Exception:  # noqa: BLE001
                pass

    def __call__(self, method: str, url: str, *, max_bytes: int, cancel: Cancel | None = None, body: bytes | None = None,
                 timeout: float = 30.0, referer: str = "") -> tuple[int, dict, bytes]:
        import requests

        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        if parts.scheme != "https" or not host or parts.username is not None or parts.password is not None:
            raise ComicError("图片地址不安全，未打开", "unsafe")
        headers = {"User-Agent": USER_AGENT, "Accept": "*/*"}
        effective_referer = referer or (WEBTOON_DEFAULT_REFERER if host in WEBTOON_CDN_HOSTS else "")
        if effective_referer:
            headers["Referer"] = effective_referer
        if body is not None:
            headers["Content-Type"] = "application/json"
        deadline = time.monotonic() + timeout
        stop_if(cancel)
        try:
            r = self._get().request(method, url, headers=headers, data=body, timeout=(8, 12), stream=True,
                                    allow_redirects=False)
        except ValueError as e:                      # validate_public_http_url: not a public address
            raise ComicError("地址不是公网地址，未连接", "unsafe") from e
        except (requests.RequestException, OSError) as e:
            raise ComicError("网络连接失败，可检查网络或代理后重试") from e
        try:
            got = bytearray()
            for chunk in r.iter_content(65536):
                stop_if(cancel)
                got += chunk
                if len(got) > max_bytes:
                    raise ComicError("返回的内容太大", "too_large")
                if time.monotonic() > deadline:
                    raise ComicError("网络太慢，已停止")
            return r.status_code, {k.lower(): v for k, v in r.headers.items()}, bytes(got)
        except (requests.RequestException, OSError) as e:
            raise ComicError("网络连接中断，可重试") from e
        finally:
            r.close()


class Limiter:
    """At most one API request per 0.25 s and 30 at-home requests a minute; waiting can be cancelled."""

    def __init__(self, clock=time.monotonic, sleep=time.sleep):
        self._clock, self._sleep = clock, sleep
        self._lock = threading.Lock()
        self._next = 0.0
        self._home: deque[float] = deque()

    def wait(self, cancel: Cancel | None, *, home: bool = False) -> None:
        while True:
            stop_if(cancel)
            with self._lock:
                now = self._clock()
                while self._home and now - self._home[0] >= 60:
                    self._home.popleft()
                delay = max(0.0, self._next - now)
                if home and len(self._home) >= 30:
                    delay = max(delay, 60 - (now - self._home[0]))
                if delay <= 0:
                    self._next = now + 0.25
                    if home:
                        self._home.append(now)
                    return
            self._sleep(min(delay, 0.1))


class _Reporter:
    """The picture reports MangaDex asks for: in the background, bounded, dropped on failure."""

    def __init__(self, http):
        self._http = http
        self._queue: deque[dict] = deque(maxlen=64)
        self._wake = threading.Condition()
        self._thread: threading.Thread | None = None
        self._closed = False

    def put(self, row: dict) -> None:
        with self._wake:
            if self._closed:
                return
            self._queue.append(row)
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name="mangadex-report", daemon=True)
                self._thread.start()
            self._wake.notify()

    def _run(self) -> None:
        while True:
            with self._wake:
                while not self._queue and not self._closed:
                    self._wake.wait()
                if self._closed:
                    return
                row = self._queue.popleft()
            try:
                self._http("POST", REPORT, max_bytes=65536, body=json.dumps(row).encode(), timeout=10)
            except Exception:  # noqa: BLE001 - a lost report must never reach the reader
                pass

    def close(self) -> None:
        with self._wake:
            self._closed = True
            self._queue.clear()
            self._wake.notify()


class MangaDexSource:
    key = "mangadex"
    title = "MangaDex"
    online = True
    reading = "single"
    right_to_left = True

    def __init__(self, proxy_getter: Callable[[], str | None] = lambda: None, *, http=None, clock=time.monotonic,
                 wall=time.time, sleep=time.sleep, max_retries: int = 2):
        self._owns_http = http is None
        self._http = Http(proxy_getter) if http is None else http
        self._clock, self._wall, self._sleep = clock, wall, sleep
        self._limit = Limiter(clock, sleep)
        self._lock = threading.Lock()
        self._blocked_until = 0.0
        self._servers: OrderedDict[str, tuple[str, str, list[str], float, str]] = OrderedDict()
        self._report = _Reporter(self._http)
        self.languages: tuple[str, ...] = LANGUAGES
        self.merge_languages: bool = False
        self.ratings: tuple[str, ...] = RATINGS
        self.category: str = "latest"
        self.max_retries: int = max(0, int(max_retries))
        self._feeds: dict[tuple, list[tuple[str, str]]] = {}

    def close(self) -> None:
        self._report.close()
        if self._owns_http:
            closer = getattr(self._http, "close", None)
            if callable(closer):
                closer()

    # ---------------------------------------------------------------- api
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
            raise ComicError(f"MangaDex 暂时限制访问，请 {max(1, int(left // 60) + 1)} 分钟后再试", "limited")

    def _block(self, seconds: float) -> None:
        with self._lock:
            self._blocked_until = max(self._blocked_until, self._clock() + seconds)

    def _api(self, path: str, query: list[tuple[str, str]], cancel: Cancel, *, home: bool = False) -> dict:
        url = f"{API}{path}" + (f"?{urlencode(query)}" if query else "")
        attempts = 1 + self.max_retries
        for attempt in range(attempts):
            self._check_block()
            self._limit.wait(cancel, home=home)
            self._check_block()
            try:
                status, headers, body = self._http("GET", url, max_bytes=MAX_JSON, cancel=cancel)
            except ComicError as e:
                if e.kind == "network" and attempt + 1 < attempts:
                    self._sleep_cancel(0.4 * (attempt + 1), cancel)
                    continue
                raise
            if status == 429:
                wait = parse_retry_after(headers, self._wall())
                if wait is not None and wait <= MAX_TRANSIENT_RETRY_WAIT and attempt + 1 < attempts:
                    self._sleep_cancel(max(0.25, wait), cancel)
                    continue
                self._block(min(3600.0, max(5.0, 60.0 if wait is None else wait)))
                self._check_block()
            if status == 403:
                self._block(600)
                self._check_block()
            if status == 404:
                raise ComicError("MangaDex 上已经没有这一项", "missing")
            if status in TRANSIENT_STATUSES and attempt + 1 < attempts:
                self._sleep_cancel(0.5 * (attempt + 1), cancel)
                continue
            if status != 200:
                raise ComicError(f"MangaDex 暂时不可用（{status}），可稍后重试")
            try:
                data = json.loads(body)
            except (ValueError, RecursionError) as e:
                raise ComicError("MangaDex 返回了无法识别的内容") from e
            if not isinstance(data, dict) or data.get("result") != "ok":
                raise ComicError("MangaDex 返回了无法识别的内容")
            return data
        raise ComicError("MangaDex 暂时不可用，可稍后重试")

    def _preferred_title_locales(self) -> tuple[str, ...]:
        out: list[str] = []
        if any(lang.startswith("zh") for lang in self.languages):
            for loc in ("zh", "zh-hk", *CHINESE_LOCALES):
                if loc not in out:
                    out.append(loc)
        for lang in self.languages:
            if lang not in out:
                out.append(lang)
        return tuple(out)

    def _title(self, attributes: dict) -> str:
        names: dict[str, str] = {}
        raw_title = attributes.get("title")
        parts = [*reversed(_list(attributes.get("altTitles"))), raw_title]
        for part in parts:
            for lang, text in _dict(part).items():
                cleaned = _text(text)
                if cleaned:
                    names[str(lang).lower()] = cleaned
        main = _text(raw_title) if isinstance(raw_title, str) else next(
            (_text(v) for v in _dict(raw_title).values() if _text(v)), ""
        )
        return next((names[lang] for lang in self._preferred_title_locales() if lang in names), main) or "未命名"

    def _extract_cover_file(self, row: dict) -> str:
        for rel in _list(row.get("relationships")):
            rel = _dict(rel)
            if rel.get("type") != "cover_art":
                continue
            attrs = _dict(rel.get("attributes"))
            name = attrs.get("fileName") or attrs.get("filename")
            if isinstance(name, str) and _FILE.fullmatch(name) and ".." not in name:
                return name
        return ""

    def _item(self, row, *, crisp: bool = False) -> ComicItem | None:
        row = _dict(row)
        a = _dict(row.get("attributes"))
        comic_id = str(row.get("id") or "")
        if not _UUID.fullmatch(comic_id):
            return None
        if any(_dict(t).get("id") in BLOCKED_TAGS for t in _list(a.get("tags"))):
            return None
        rating = a.get("contentRating") or "safe"
        if rating not in self.ratings:
            return None
        cover_file = self._extract_cover_file(row)
        suffix = ".512.jpg" if crisp else ".256.jpg"
        cover = f"{COVERS}/{comic_id}/{cover_file}{suffix}" if cover_file else ""
        year = a.get("year")
        return ComicItem(self.key, comic_id, self._title(a), cover, _text(str(year)) if year else "")

    def _rating_query(self) -> list[tuple[str, str]]:
        return [("contentRating[]", r) for r in self.ratings]

    def _browse_languages(self) -> list[str]:
        return [x for x in self.languages if x.startswith("zh")] or list(self.languages)

    def _manga_catalog(
        self,
        page: int,
        cancel: Cancel,
        *,
        order: tuple[str, str] = ("followedCount", "desc"),
        tag_id: str = "",
        languages: list[str] | tuple[str, ...] | None = None,
        original_languages: list[str] | tuple[str, ...] = (),
    ) -> ComicPage:
        page = max(1, int(page))
        offset = (page - 1) * PAGE
        if offset + PAGE > 10_000:
            raise ComicError("MangaDex 最多翻到第 416 页，请换更具体的关键词", "missing")
        langs = list(languages) if languages is not None else self._browse_languages()
        q: list[tuple[str, str]] = [
            ("limit", str(PAGE)),
            ("offset", str(offset)),
            ("includes[]", "cover_art"),
            ("hasAvailableChapters", "true"),
            *self._rating_query(),
            *(("availableTranslatedLanguage[]", x) for x in langs),
            *(("originalLanguage[]", x) for x in original_languages),
            *(("excludedTags[]", x) for x in sorted(BLOCKED_TAGS)),
        ]
        if tag_id:
            q.append(("includedTags[]", tag_id))
        q.append((f"order[{order[0]}]", order[1]))
        data = self._api("/manga", q, cancel)
        items = [i for i in map(self._item, _list(data.get("data"))[:PAGE]) if i is not None]
        total = data.get("total") if isinstance(data.get("total"), int) else 0
        return ComicPage(items, page, offset + PAGE < min(total, 10_000 - PAGE), total)

    # ---------------------------------------------------------------- ComicSource
    def browse(self, category: str, page: int, cancel: Cancel) -> ComicPage:
        """Browse MangaDex by feed/ranking/genre with automatic fallback on transient upstream degradation."""
        page = max(1, int(page))
        cat = (category or "latest").strip().lower()
        if cat == "latest":
            try:
                return self._readable(page, cancel)
            except ComicError as e:
                if e.kind != "network":
                    raise
                return self._manga_catalog(page, cancel, order=("latestUploadedChapter", "desc"))
        if cat == "popular":
            try:
                res = self._manga_catalog(page, cancel, order=("followedCount", "desc"))
                if res.items or page > 1:
                    return res
            except ComicError as e:
                if e.kind != "network":
                    raise
            return self._readable(page, cancel)
        if cat == "rating":
            try:
                res = self._manga_catalog(page, cancel, order=("rating", "desc"))
                if res.items or page > 1:
                    return res
            except ComicError as e:
                if e.kind != "network":
                    raise
            return self._manga_catalog(page, cancel, order=("followedCount", "desc"))
        genre = GENRE_TAGS.get(cat)
        if genre is None:
            raise ComicError("没有这个分类", "missing")
        tag_id = genre[1]
        try:
            res = self._manga_catalog(page, cancel, order=("followedCount", "desc"), tag_id=tag_id)
            if res.items or page > 1:
                return res
        except ComicError as e:
            if e.kind != "network":
                raise
        return self._manga_catalog(
            page,
            cancel,
            order=("latestUploadedChapter", "desc"),
            tag_id=tag_id,
            languages=list(self.languages),
        )

    def search(self, query: str, page: int, cancel: Cancel) -> ComicPage:
        page = max(1, int(page))
        offset = (page - 1) * PAGE
        if offset + PAGE > 10_000:
            raise ComicError("MangaDex 最多翻到第 416 页，请换更具体的关键词", "missing")
        text = _text(query, 120)
        if not text:
            return self.browse(self.category, page, cancel)
        q = [("limit", str(PAGE)), ("offset", str(offset)), ("includes[]", "cover_art"), ("hasAvailableChapters", "true"),
             *self._rating_query(), *(("availableTranslatedLanguage[]", x) for x in self.languages),
             *(("excludedTags[]", x) for x in sorted(BLOCKED_TAGS))]
        q += [("title", text), ("order[relevance]", "desc")]
        data = self._api("/manga", q, cancel)
        items = [i for i in map(self._item, _list(data.get("data"))[:PAGE]) if i is not None]
        total = data.get("total") if isinstance(data.get("total"), int) else 0
        return ComicPage(items, page, offset + PAGE < min(total, 10_000 - PAGE), total)

    def _readable(self, page: int, cancel: Cancel) -> ComicPage:
        """The works with the newest chapters that can be read here: no links to other sites, Chinese first."""
        languages = self._browse_languages()
        offset = (page - 1) * CHAPTERS
        data = self._api("/chapter", [("limit", str(CHAPTERS)), ("offset", str(offset)), ("order[readableAt]", "desc"), *ONLY_HERE,
                                      *self._rating_query(), *(("translatedLanguage[]", x) for x in languages)], cancel)
        ids = list(dict.fromkeys(
            rel["id"]
            for row in _list(data.get("data"))[:CHAPTERS]
            for rel in map(_dict, _list(_dict(row).get("relationships")))
            if rel.get("type") == "manga" and isinstance(rel.get("id"), str) and _UUID.fullmatch(rel["id"])
        ))
        total = data.get("total") if isinstance(data.get("total"), int) else 0
        items: list[ComicItem] = []
        if ids:
            rows = self._api("/manga", [("limit", "100"), ("includes[]", "cover_art"), *self._rating_query(), *(("ids[]", x) for x in ids),
                                        *(("excludedTags[]", x) for x in sorted(BLOCKED_TAGS))], cancel)
            known = {i.id: i for i in map(self._item, _list(rows.get("data"))[:100]) if i is not None}
            items = [known[x] for x in ids if x in known]
        return ComicPage(items, page, offset + CHAPTERS < min(total, 10_000 - CHAPTERS), total)

    @staticmethod
    def page_url(comic_id: str) -> str:
        return f"{SITE}/title/{_uuid(comic_id)}"

    def detail(self, comic_id: str, cancel: Cancel) -> ComicDetail:
        data = self._api(f"/manga/{_uuid(comic_id)}", [("includes[]", x) for x in ("cover_art", "author", "artist")], cancel)
        row = _dict(data.get("data"))
        item = self._item(row, crisp=True)
        if item is None:
            raise ComicError("这部作品不在当前的内容分级范围内", "missing")
        a = _dict(row.get("attributes"))
        raw_desc = a.get("description")
        about = {str(k).lower(): v for k, v in _dict(raw_desc).items() if isinstance(v, str) and v.strip()}
        people = {_text(_dict(_dict(r).get("attributes")).get("name"), 80) for r in _list(row.get("relationships"))
                  if _dict(r).get("type") in ("author", "artist")} - {""}
        tags: list[str] = []
        for t in _list(a.get("tags")):
            t_names = {str(k).lower(): v for k, v in _dict(_dict(_dict(t).get("attributes")).get("name")).items()}
            t_label = next((_text(t_names.get(loc), 40) for loc in (*CHINESE_LOCALES, "en") if _text(t_names.get(loc), 40)), "")
            if t_label:
                tags.append(t_label)
        if isinstance(raw_desc, str):
            text = raw_desc
        else:
            text = next(
                (about[x] for x in (*CHINESE_LOCALES, "en", "ja") if x in about),
                next(iter(about.values()), ""),
            )
        return ComicDetail(item, text.strip()[:4000], tuple(sorted(people)), tuple(tags), f"{SITE}/title/{item.id}")

    def chapters(self, comic_id: str, page: int, cancel: Cancel) -> ChapterPage:
        page = max(1, int(page))
        offset = (page - 1) * CHAPTERS
        base = [("limit", str(CHAPTERS)), ("offset", str(offset)), ("order[chapter]", "asc"), ("includes[]", "scanlation_group"),
                *self._rating_query()]
        chinese = [x for x in self.languages if x.startswith("zh")]
        if self.merge_languages:
            # bilingual merge mode: query all configured languages together, then prefer Chinese per chapter number
            choices = [[*(("translatedLanguage[]", x) for x in self.languages), *extra]
                       for extra in (ONLY_HERE, ())]
        else:
            # readable here and Chinese, then readable here, then everything; the first that has anything is kept for the next pages
            choices = [[*(("translatedLanguage[]", x) for x in group), *extra]
                       for group, extra in (((chinese, ONLY_HERE),) if chinese else ()) + ((self.languages, ONLY_HERE), (self.languages, ()))]
        key = (_uuid(comic_id), self.languages, self.ratings, bool(self.merge_languages))
        with self._lock:
            kept = self._feeds.get(key)
        data: dict = {}
        for choice in [kept] if kept is not None else choices:
            data = self._api(f"/manga/{key[0]}/feed", base + choice, cancel)
            if data.get("total"):
                with self._lock:
                    if len(self._feeds) > 200:
                        self._feeds.clear()
                    self._feeds[key] = choice
                break
        out = []
        for row in map(_dict, _list(data.get("data"))[:CHAPTERS]):
            a = _dict(row.get("attributes"))
            if not _UUID.fullmatch(str(row.get("id") or "")):
                continue
            groups = [_text(_dict(_dict(r).get("attributes")).get("name"), 80) for r in _list(row.get("relationships"))
                      if _dict(r).get("type") == "scanlation_group"]
            pages = a.get("pages") if isinstance(a.get("pages"), int) else 0
            link = a.get("externalUrl") if isinstance(a.get("externalUrl"), str) else ""
            if not link and pages <= 0:
                link = f"{SITE}/chapter/{row['id']}"
            link = link if urlsplit(link).scheme == "https" else ""
            raw_num = a.get("chapter")
            number = _text(str(raw_num) if isinstance(raw_num, (int, float)) else raw_num, 20)
            name = _text(a.get("title"), 160)
            title = " ".join(x for x in (f"第 {number} 话" if number else "", name) if x) or "单篇"
            out.append(Chapter(row["id"], title, number, _text(a.get("translatedLanguage"), 12),
                               "、".join(g for g in groups if g), max(0, pages), link))
        if self.merge_languages and chinese:
            zh_nums = {c.number for c in out if c.number and c.language.lower().startswith("zh")}
            if zh_nums:
                out = [c for c in out if not c.number or c.language.lower().startswith("zh") or c.number not in zh_nums]
        total = data.get("total") if isinstance(data.get("total"), int) else 0
        return ChapterPage(out, page, offset + CHAPTERS < min(total, 10_000 - CHAPTERS), total)

    def _server(self, chapter_id: str, cancel: Cancel, *, fresh: bool = False) -> tuple[str, str, list[str], float, str]:
        with self._lock:
            known = self._servers.get(chapter_id)
        if known is not None and not fresh and self._clock() - known[3] < BASE_TTL:
            return known
        data = self._api(f"/at-home/server/{_uuid(chapter_id)}", [], cancel, home=True)
        chapter = _dict(data.get("chapter"))
        base, digest = data.get("baseUrl"), chapter.get("hash")
        raw_data = chapter.get("data")
        raw_saver = chapter.get("dataSaver")
        if isinstance(raw_data, list) and raw_data:
            files, quality_path = raw_data, "data"
        elif isinstance(raw_saver, list) and raw_saver and (raw_data == [] or raw_data is None):
            files, quality_path = raw_saver, "data-saver"
        else:
            files, quality_path = _list(raw_data), "data"
        if (
            not isinstance(base, str)
            or urlsplit(base).scheme != "https"
            or not isinstance(digest, str)
            or not _HASH.fullmatch(digest)
            or not all(isinstance(f, str) and _FILE.fullmatch(f) and ".." not in f for f in files)
        ):
            raise ComicError("MangaDex 返回了无法识别的内容")
        got = (base.rstrip("/"), digest, files[:5000], self._clock(), quality_path)
        with self._lock:
            self._servers[chapter_id] = got
            self._servers.move_to_end(chapter_id)
            while len(self._servers) > 8:
                self._servers.popitem(last=False)
        return got

    def pages(self, chapter_id: str, cancel: Cancel) -> list[PageRef]:
        files = self._server(chapter_id, cancel)[2]
        if not files:
            raise ComicError("这一话没有可以在这里看的页", "external")
        return [PageRef(chapter_id, i, name) for i, name in enumerate(files)]

    def read(self, page: PageRef, cancel: Cancel) -> bytes:
        server = self._server(page.chapter_id, cancel)
        for attempt in range(2):
            if page.name not in server[2]:
                raise ComicError("找不到这一页", "missing")
            quality_path = server[4] if len(server) > 4 else "data"
            try:
                return self._picture(f"{server[0]}/{quality_path}/{server[1]}/{page.name}", cancel)
            except ComicError as e:
                if (
                    attempt
                    or e.kind in ("cancelled", "limited", "unsafe", "too_large", "unsupported")
                    or getattr(e, "_no_http_response", False)
                ):
                    raise
                with self._lock:
                    known = self._servers.get(page.chapter_id)
                # another page may already have asked for a new host
                server = known if known is not None and known is not server else self._server(page.chapter_id, cancel, fresh=True)
        raise AssertionError("unreachable")

    def _picture(self, url: str, cancel: Cancel) -> bytes:
        self._check_block()
        start, body, cached, failure, got_response = self._clock(), b"", False, None, False
        try:
            status, headers, body = self._http("GET", url, max_bytes=MAX_PAGE_BYTES, cancel=cancel, timeout=60)
            got_response = True
            cached = headers.get("x-cache", "").upper().startswith("HIT")
            if status == 429:
                wait = parse_retry_after(headers, self._wall())
                self._block(min(3600.0, max(5.0, 60.0 if wait is None else wait)))
                self._check_block()
            elif status == 403:
                wait = parse_retry_after(headers, self._wall())
                if wait is not None:
                    self._block(min(3600.0, max(5.0, wait)))
                    self._check_block()
                failure = ComicError("这页暂时取不到，可重试")
            elif status != 200:
                failure = ComicError("这页暂时取不到，可重试")
            else:
                ctype = str(headers.get("content-type", "")).lower()
                head = body[:64].lstrip().lower()
                if "text/html" in ctype or head.startswith((b"<html", b"<!doctype")):
                    failure = ComicError("这页暂时取不到，可重试", "network")
                else:
                    check_image(body)
        except ComicError as e:
            if not got_response:
                e._no_http_response = True  # type: ignore[attr-defined]
            failure = e
        host = (urlsplit(url).hostname or "").lower()
        should_report = (
            (
                failure is None
                or (
                    got_response
                    and failure.kind not in ("cancelled", "unsafe", "too_large", "unsupported", "limited")
                )
            )
            and not (host == "mangadex.org" or host.endswith(".mangadex.org"))
        )
        if should_report:
            self._report.put({"url": url, "success": failure is None, "cached": cached, "bytes": len(body),
                              "duration": int((self._clock() - start) * 1000)})
        if failure is not None:
            raise failure
        return body

    def cover(self, url: str, cancel: Cancel) -> bytes:
        crisp = crisp_cover_url(url)
        if not crisp:
            raise ComicError("没有封面", "missing")
        self._check_block()
        candidates = [crisp] if crisp == url else [crisp, url]
        for candidate in candidates:
            attempts = 1 + min(1, self.max_retries)
            for attempt in range(attempts):
                self._check_block()
                status, headers, body = self._http("GET", candidate, max_bytes=MAX_COVER, cancel=cancel)
                if status == 429:
                    wait = parse_retry_after(headers, self._wall())
                    if wait is not None and wait <= MAX_TRANSIENT_RETRY_WAIT and attempt + 1 < attempts:
                        self._sleep_cancel(max(0.25, wait), cancel)
                        continue
                    self._block(min(3600.0, max(5.0, 60.0 if wait is None else wait)))
                    self._check_block()
                if status in TRANSIENT_STATUSES and attempt + 1 < attempts:
                    self._sleep_cancel(0.3 * (attempt + 1), cancel)
                    continue
                if status == 200:
                    check_image(body)
                    return body
                break
        raise ComicError("没有封面", "missing")
