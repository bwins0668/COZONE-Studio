"""MissAV catalog layer for the 聚合视频 section (pure, headless-testable).

The W1 probe (G2) established the contract with the real site:

* ``missav.ws`` sits behind a Cloudflare passive challenge.  Plain ``requests``
  gets 403, the embedded QtWebEngine with an ordinary desktop UA passes it in
  ~2 s and the clearance cookie persists in the profile — so the catalog is
  fetched through the hidden fetcher view in ``vhub_section`` using
  :data:`CARDS_JS` below; this module only builds URLs and parses payloads.
* Covers live on ``d.surrit.com/{slug}/cover-t.jpg`` and are served to plain
  ``requests`` with no Referer (probe #3: 200, image/jpeg) — PictureQueue can
  load them off the GUI thread via :func:`fetch_cover`.
* Video pages play in-view through the site's own hls.js; the playlist URL
  (``c.surrit.com/{uuid}/playlist.m3u8``) is observable afterwards from
  performance resource entries (:data:`M3U8_JS`).
* The Cloudflare interstitial title contains ``請稍候`` / ``请稍候`` /
  ``Just a moment`` — :data:`INTERSTITIAL_MARKERS` drives the wait loop.

List card shape (from the real page, ``missav_list.html`` fixture)::

    <div @mouseenter="setPreview('<uuid>')" @click="clickPreview('<uuid>')" class="thumbnail group">
      <a href="https://missav.ws/<slug>">
        <video data-src="https://d.surrit.com/<slug>/preview.mp4"></video>
        <img class="lozad" data-src="https://d.surrit.com/<slug>/cover-t.jpg" alt="<long title>">
      </a>
      <span class="absolute bottom-1 left-1 …">中文字幕</span>
      <span class="absolute bottom-1 right-1 …">2:37:54</span>
      <a class="text-secondary …" href="…">HMN-916 【…標題…】</a>
    </div>

No Instagram, no site credentials, no API keys — only public page scraping at
human, on-demand frequency (one page per explicit user action).
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import re
from urllib.parse import quote

DEFAULT_BASE = "https://missav.ws"
COVER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
)

#: category key -> (label, path) — all confirmed on the live list page.
CATEGORIES: tuple[tuple[str, str, str], ...] = (
    ("chinese-subtitle", "中文字幕", "/dm278/chinese-subtitle"),
    ("new", "最新", "/new"),
    ("today-hot", "今日热门", "/dm301/today-hot"),
    ("weekly-hot", "本周热门", "/dm170/weekly-hot"),
    ("monthly-hot", "本月热门", "/dm273/monthly-hot"),
)
CATEGORY_KEYS: tuple[str, ...] = tuple(k for k, _, _ in CATEGORIES)

INTERSTITIAL_MARKERS: tuple[str, ...] = ("請稍候", "请稍候", "just a moment")

#: run in the loaded list page; returns a JSON array of card dicts.
CARDS_JS = r"""
(() => {
  const out = [];
  for (const thumb of document.querySelectorAll('.thumbnail')) {
    const a = thumb.querySelector('a[href]');
    if (!a) continue;
    const href = a.href || '';
    if (href.indexOf(location.host) === -1) continue;
    const img = thumb.querySelector('img[data-src]') || thumb.querySelector('img');
    const video = thumb.querySelector('video[data-src]');
    const links = [...thumb.querySelectorAll('a')];
    const titleA = links[links.length - 1];
    let badge = '';
    let duration = '';
    for (const s of thumb.querySelectorAll('span')) {
      const t = (s.textContent || '').trim();
      if (!t) continue;
      if (!badge && /字幕|无码|破解|泄露|4K/.test(t)) badge = t.slice(0, 12);
      if (!duration && /^\d+:\d{2}(:\d{2})?$/.test(t)) duration = t;
    }
    out.push({
      url: href,
      cover: img ? (img.getAttribute('data-src') || img.getAttribute('src') || '') : '',
      preview: video ? (video.getAttribute('data-src') || '') : '',
      title: titleA ? (titleA.textContent || '').trim().slice(0, 160) : (img ? (img.getAttribute('alt') || '').slice(0, 160) : ''),
      duration: duration,
      badge: badge,
    });
  }
  return JSON.stringify(out.slice(0, 120));
})()
"""

#: run in a loaded video page; returns a JSON array of observed m3u8 URLs.
M3U8_JS = r"""
(() => JSON.stringify(
  performance.getEntriesByType('resource')
    .map(e => e.name)
    .filter(n => /\.m3u8/i.test(n))
    .slice(0, 4)
))()
"""


@dataclass(frozen=True)
class MissAvCard:
    url: str
    cover: str
    title: str
    duration: str = ""
    badge: str = ""
    preview: str = ""
    uuid: str = ""


def is_interstitial_title(title: str) -> bool:
    """True while the page is not ready: empty title (still loading) or the
    Cloudflare challenge page (``請稍候`` / ``请稍候`` / ``Just a moment``)."""
    low = str(title or "").lower()
    if not low.strip():
        return True
    return any(m in low for m in INTERSTITIAL_MARKERS)


def list_url(category: str = "chinese-subtitle", page: int = 1, base: str = DEFAULT_BASE) -> str:
    """Absolute URL of one catalog page (``?page=N`` confirmed live)."""
    path = dict((k, p) for k, _, p in CATEGORIES).get(category, "/dm278/chinese-subtitle")
    url = f"{base.rstrip('/')}{path}"
    page = int(page or 1)
    if page > 1:
        url = f"{url}?page={page}"
    return url


def search_url(query: str, base: str = DEFAULT_BASE) -> str:
    """Search URL.  The live search route was not probed; the section treats a
    page with zero parsed cards as 'no result' and offers the browser fallback."""
    q = quote(str(query or "").strip(), safe="")
    return f"{base.rstrip('/')}/search?q={q}"


def detail_url(slug: str, base: str = DEFAULT_BASE) -> str:
    return f"{base.rstrip('/')}/{str(slug).strip('/')}"


def parse_cards_js(payload: str | None) -> list[MissAvCard]:
    """Parse the JSON string returned by :data:`CARDS_JS` in the live DOM."""
    try:
        rows = json.loads(payload or "[]")
    except Exception:  # noqa: BLE001 - malformed JS payloads degrade to empty
        return []
    cards: list[MissAvCard] = []
    for row in rows if isinstance(rows, list) else []:
        try:
            url = str(row.get("url") or "").strip()
            cover = str(row.get("cover") or "").strip()
            title = str(row.get("title") or "").strip()
        except Exception:  # noqa: BLE001
            continue
        if not url or not cover:
            continue
        if cover.startswith("data:"):
            continue
        cards.append(
            MissAvCard(
                url=url,
                cover=cover,
                title=title or url.rsplit("/", 1)[-1],
                duration=str(row.get("duration") or "").strip(),
                badge=str(row.get("badge") or "").strip(),
                preview=str(row.get("preview") or "").strip(),
            )
        )
    return cards


# --------------------------------------------------------------------- regex fallback
#: a live page server-renders 12 cards; more stream in on scroll (we page instead).
_RE_CARD_SPLIT = re.compile(r'class="thumbnail\b')
_RE_HREF = re.compile(r'href="(https?://[^"]+)"')
_RE_COVER = re.compile(r'<img[^>]*data-src="(https?://[^"]*cover[^"]*)"[^>]*alt="([^"]*)"')
_RE_PREVIEW = re.compile(r'<video[^>]*data-src="(https?://[^"]*preview\.mp4)"')
_RE_DURATION = re.compile(r'bottom-1 right-1[^>]*>\s*([\d:]{1,3}:\d{2}(?::\d{2})?)\s*</span>')
_RE_BADGE = re.compile(r'bottom-1 left-1[^>]*>\s*([^<]{1,12})\s*</span>')
_RE_TITLE = re.compile(r'<a class="text-secondary[^"]*"[^>]*>\s*(.*?)\s*</a>', re.S)
_TAG = re.compile(r"<[^>]+>")


def parse_cards_html(html: str) -> list[MissAvCard]:
    """Regex parser over the server-rendered list HTML (fixture/tests, and the
    fallback path if a page is ever fetched as raw HTML)."""
    cards: list[MissAvCard] = []
    chunks = _RE_CARD_SPLIT.split(str(html or ""))
    for chunk in chunks[1:]:
        window = chunk[:6000]
        m_cover = _RE_COVER.search(window)
        m_href = _RE_HREF.search(window)
        if not (m_cover and m_href):
            continue
        title = ""
        m_title = _RE_TITLE.search(window)
        if m_title:
            title = _TAG.sub("", m_title.group(1)).strip()
        alt = m_cover.group(2).strip()
        m_dur = _RE_DURATION.search(window)
        m_badge = _RE_BADGE.search(window)
        m_prev = _RE_PREVIEW.search(window)
        cards.append(
            MissAvCard(
                url=m_href.group(1),
                cover=m_cover.group(1),
                title=title or alt[:160],
                duration=(m_dur.group(1).strip() if m_dur else ""),
                badge=(m_badge.group(1).strip() if m_badge else ""),
                preview=(m_prev.group(1) if m_prev else ""),
            )
        )
    return cards


def parse_m3u8_js(payload: str | None) -> list[str]:
    """Parse the JSON string returned by :data:`M3U8_JS`."""
    try:
        rows = json.loads(payload or "[]")
    except Exception:  # noqa: BLE001
        return []
    return [str(u) for u in rows if isinstance(u, str) and ".m3u8" in u.lower()][:4]


def fetch_cover(url: str, stop=None) -> bytes:
    """PictureQueue worker: GET one cover from the surrit CDN.

    Honest desktop UA, no system proxy, 10 s timeout, 4 MB cap, SSRF/compliance
    validation via :func:`cozone.core.vhub_models.validate_vhub_url`.
    """
    from .vhub_models import validate_vhub_url
    import requests  # local import: keeps the module importable without requests

    safe_url = validate_vhub_url(str(url))
    session = requests.Session()
    session.trust_env = False
    session.headers["User-Agent"] = COVER_UA
    session.headers["Accept"] = "image/avif,image/webp,image/*;q=0.8,*/*;q=0.8"
    try:
        with session.get(safe_url, timeout=10, stream=True, allow_redirects=True) as r:
            r.raise_for_status()
            body = b""
            for chunk in r.iter_content(64 * 1024):
                body += chunk
                if len(body) >= 4 * 1024 * 1024 or (stop is not None and stop()):
                    break
    finally:
        session.close()
    is_jpeg = body[:3] == b"\xff\xd8\xff"
    is_png = body[:4] == b"\x89PNG"
    is_webp = len(body) >= 12 and body[:4] == b"RIFF" and body[8:12] == b"WEBP"
    is_gif = body[:6] in (b"GIF87a", b"GIF89a")
    if not (is_jpeg or is_png or is_webp or is_gif):
        raise ValueError(f"vhub_missav: not an image: {safe_url[:80]}")
    return body
