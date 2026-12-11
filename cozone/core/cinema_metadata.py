"""Anonymous, bounded open-API metadata enricher (rating, HD poster, synopsis) for COZONE Cinema 5.0."""
from __future__ import annotations

from dataclasses import dataclass
import os
import re
from urllib.parse import quote

import requests

from .cinema_curated import extract_rating_from_text, lookup_curated_rating

_SEASON_NOISE_RE = re.compile(r"(?:第[一二三四五六七八九十\d]+[季部期]|Season\s*\d+|HD|1080[pP]|4[kK]|国语|粤语|中字).*$")


@dataclass(frozen=True)
class CinemaMetadataResult:
    title_key: str
    rating: str = ""
    poster_url: str = ""
    summary: str = ""
    director: str = ""
    actor: str = ""


def normalize_meta_title(title: str) -> str:
    cleaned = _SEASON_NOISE_RE.sub("", str(title or "").strip()).strip(" ·-_()（）[]【】")
    return cleaned or str(title or "").strip()


def resolve_rating_badge(title: str, *, remarks: str = "", store=None) -> str:
    """Resolve a crisp rating string (e.g. '8.9') from remarks, cached metadata, or Douban/Bangumi curated index."""
    from_rem = extract_rating_from_text(remarks)
    if from_rem:
        return from_rem
    if store is not None:
        try:
            key = normalize_meta_title(title)
            if key:
                cached = store.get_cached_metadata(key)
                if isinstance(cached, dict):
                    r = str(cached.get("rating") or "").strip()
                    if r:
                        return r
        except Exception:
            pass
    return lookup_curated_rating(title)


def fetch_open_cinema_metadata(
    title: str,
    *,
    year: str = "",
    proxy: str | None = None,
    timeout: float = 3.5,
) -> CinemaMetadataResult | None:
    """Query anonymous public Bangumi / iTunes metadata APIs with strict timeout; never raises."""
    query = normalize_meta_title(title)
    if not query or len(query) < 2:
        return None
    curated_rating = lookup_curated_rating(query)
    if os.environ.get("PYTEST_CURRENT_TEST"):
        if curated_rating:
            return CinemaMetadataResult(title_key=query.casefold(), rating=curated_rating)
        return None
    proxies = {"http": proxy, "https": proxy} if proxy else None
    hdrs = {"User-Agent": "COZONE/0.80 (Desktop Media Metadata)"}

    # 1. Bangumi public API (great for anime, East Asian dramas & films, returns Chinese synopsis + rating!)
    try:
        url = f"https://api.bgm.tv/search/subject/{quote(query, safe='')}?responseGroup=medium&max_results=3"
        with requests.Session() as sess:
            sess.trust_env = False
            resp = sess.get(url, headers=hdrs, proxies=proxies, timeout=timeout)
            if resp.status_code == 200:
                data = resp.json()
                items = data.get("list") if isinstance(data, dict) else None
                if isinstance(items, list) and items:
                    pick = items[0]
                    if year:
                        for cand in items:
                            if str(year) in str(cand.get("air_date") or ""):
                                pick = cand
                                break
                    rating_obj = pick.get("rating") if isinstance(pick.get("rating"), dict) else {}
                    score = rating_obj.get("score")
                    rating = f"{float(score):.1f}" if score and float(score) > 0 else ""
                    imgs = pick.get("images") if isinstance(pick.get("images"), dict) else {}
                    poster = str(imgs.get("large") or imgs.get("common") or "").strip()
                    summary = " ".join(str(pick.get("summary") or "").split())[:420]
                    if rating or poster or summary:
                        return CinemaMetadataResult(
                            title_key=query.casefold(),
                            rating=rating,
                            poster_url=poster,
                            summary=summary,
                        )
    except Exception:
        pass

    # 2. Apple iTunes public movie/TV search API (global fallback for Western/HK/TW films)
    try:
        url = f"https://itunes.apple.com/search?term={quote(query, safe='')}&media=movie&country=cn&limit=3"
        with requests.Session() as sess:
            sess.trust_env = False
            resp = sess.get(url, headers=hdrs, proxies=proxies, timeout=timeout)
            if resp.status_code == 200:
                data = resp.json()
                rows = data.get("results") if isinstance(data, dict) else None
                if isinstance(rows, list) and rows:
                    pick = rows[0]
                    poster = str(pick.get("artworkUrl100") or "").replace("100x100bb", "600x600bb")
                    summary = " ".join(str(pick.get("longDescription") or pick.get("shortDescription") or "").split())[:420]
                    director = str(pick.get("artistName") or "").strip()[:80]
                    if poster or summary or director:
                        return CinemaMetadataResult(
                            title_key=query.casefold(),
                            poster_url=poster,
                            summary=summary,
                            director=director,
                        )
    except Exception:
        pass
    return None
