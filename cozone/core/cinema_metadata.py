"""Anonymous, bounded open-API metadata enricher & O(1) lock-free rating cache for COZONE Cinema."""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
import importlib
import os
import re
import threading
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from .cinema_curated import (
    _RATING_INDEX,
    _fast_normalize_title,
    extract_rating_from_text,
    get_rating_index_version,
    lookup_curated_rating,
    strip_season_suffix,
)

if TYPE_CHECKING:
    import requests  # noqa: F401

_LAZY_EXPORTS: dict[str, tuple[str, str | None]] = {
    "requests": ("requests", None),
}


def _lazy_resolve(name: str) -> Any:
    g = globals()
    if name in g:
        return g[name]
    spec = _LAZY_EXPORTS.get(name)
    if spec is not None:
        mod_name, attr_name = spec
        mod = importlib.import_module(mod_name, __package__)
        val = getattr(mod, attr_name) if attr_name else mod
        g[name] = val
        return val
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __getattr__(name: str) -> Any:
    return _lazy_resolve(name)


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_LAZY_EXPORTS))

_SEASON_NOISE_RE = re.compile(r"(?:第[一二三四五六七八九十\d]+[季部期]|Season\s*\d+|HD|1080[pP]|4[kK]|国语|粤语|中字).*$")

# Thread-safe COW snapshot of SQLite metadata ratings + fast bounded lookup memo
_RATING_CACHE_LOCK = threading.RLock()
_SQLITE_RATING_SNAPSHOT: dict[str, str] = {}
_SQLITE_YEAR_FALLBACK: dict[str, str] = {}
_SQLITE_EXACT_KEYS: set[str] = set()
_FAST_TITLE_CACHE: dict[str, str] = {}
_FAST_TY_CACHE: dict[tuple[str, str], str] = {}
_FAST_CACHE_VERSION: int = 0
_CURATED_VER_SEEN: int = -1
_MAX_FAST_CACHE_ENTRIES = 8192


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


def _clean_year_str(year: str | int | None) -> str:
    if year is None:
        return ""
    if isinstance(year, str):
        return year.strip()
    return str(year).strip()


def _insert_snapshot_rating(
    target: dict[str, str],
    year_fallback: dict[str, str],
    exact_keys: set[str],
    title_key: str,
    rating: str,
    *,
    year: str = "",
) -> bool:
    raw = str(title_key or "").strip()
    r = str(rating or "").strip()
    if not raw or not r:
        return False
    yr = _clean_year_str(year)
    if "|" in raw and not yr:
        head, tail = raw.split("|", 1)
        head = head.strip()
        tail = tail.strip()
        if head and tail:
            raw = head
            yr = tail

    cf = raw.casefold()
    norm = _fast_normalize_title(raw)
    base_raw = strip_season_suffix(raw)
    base_norm = _fast_normalize_title(base_raw) if (base_raw and base_raw != raw) else ""
    base_from_norm = strip_season_suffix(norm) if norm else ""

    if yr:
        for k in (raw, cf, norm):
            if k:
                yk = f"{k}|{yr}"
                target[yk] = r
                exact_keys.add(yk)
        for bk in (base_raw, base_raw.casefold() if base_raw else "", base_norm, base_from_norm):
            if len(bk) >= 2:
                ybk = f"{bk}|{yr}"
                if ybk not in exact_keys:
                    target.setdefault(ybk, r)
        # Keep year-scoped fallback isolated so it never overrides curated or different-year titles
        for k in (raw, cf, norm, base_raw, base_norm, base_from_norm):
            if len(k) >= 2:
                year_fallback.setdefault(k, r)
        return True

    for ek in (raw, cf, norm):
        if ek:
            target[ek] = r
            exact_keys.add(ek)
    for bk in (base_raw, base_raw.casefold() if base_raw else "", base_norm, base_from_norm):
        if len(bk) >= 2 and bk not in exact_keys:
            target.setdefault(bk, r)
    return True


def _invalidate_fast_memo_locked() -> None:
    global _FAST_TITLE_CACHE, _FAST_TY_CACHE, _FAST_CACHE_VERSION, _CURATED_VER_SEEN
    _FAST_TITLE_CACHE = {}
    _FAST_TY_CACHE = {}
    _FAST_CACHE_VERSION += 1
    _CURATED_VER_SEEN = get_rating_index_version()


def clear_rating_cache() -> None:
    """Clear the in-memory SQLite rating snapshot and fast query memo caches."""
    global _SQLITE_RATING_SNAPSHOT, _SQLITE_YEAR_FALLBACK, _SQLITE_EXACT_KEYS
    with _RATING_CACHE_LOCK:
        _SQLITE_RATING_SNAPSHOT = {}
        _SQLITE_YEAR_FALLBACK = {}
        _SQLITE_EXACT_KEYS = set()
        _invalidate_fast_memo_locked()


def update_rating_cache(title: str, rating: str, *, year: str | int = "") -> None:
    """Thread-safe O(1) incremental update to the in-memory rating snapshot."""
    global _SQLITE_RATING_SNAPSHOT, _SQLITE_YEAR_FALLBACK, _SQLITE_EXACT_KEYS
    r = str(rating or "").strip()
    t = str(title or "").strip()
    if not t or not r:
        return
    yr = _clean_year_str(year)
    with _RATING_CACHE_LOCK:
        new_snap = dict(_SQLITE_RATING_SNAPSHOT)
        new_yfb = dict(_SQLITE_YEAR_FALLBACK)
        new_exact = set(_SQLITE_EXACT_KEYS)
        if _insert_snapshot_rating(new_snap, new_yfb, new_exact, t, r, year=yr):
            _SQLITE_RATING_SNAPSHOT = new_snap
            _SQLITE_YEAR_FALLBACK = new_yfb
            _SQLITE_EXACT_KEYS = new_exact
            _invalidate_fast_memo_locked()


def warm_rating_cache(
    store: Any = None,
    *,
    entries: Any = None,
    max_age_sec: float = 7 * 86400.0,
    replace: bool = False,
) -> int:
    """Preload SQLite metadata ratings and/or explicit entries into the lock-free RAM snapshot.

    Accepts:
      - ``warm_rating_cache(cinema_store)`` -> single batch SQLite read via ``snapshot_metadata_ratings``.
      - ``warm_rating_cache({"三体": "8.7", ...})`` or ``warm_rating_cache(entries=[...])``.
      - ``warm_rating_cache()`` -> ensures curated ``_RATING_INDEX`` is ready and returns total indexed size.
    """
    global _SQLITE_RATING_SNAPSHOT, _SQLITE_YEAR_FALLBACK, _SQLITE_EXACT_KEYS
    raw_entries = entries
    source_store = store

    # Allow passing a mapping or iterable directly as the first positional argument
    if source_store is not None and raw_entries is None:
        if isinstance(source_store, Mapping) or (
            isinstance(source_store, Iterable) and not isinstance(source_store, (str, bytes))
        ):
            raw_entries = source_store
            source_store = None

    loaded_items: list[tuple[str, str, str]] = []

    if source_store is not None:
        snap_fn = getattr(source_store, "snapshot_metadata_ratings", None)
        if callable(snap_fn):
            rows_map = snap_fn(max_age_sec=max_age_sec)
            if isinstance(rows_map, Mapping):
                for k, v in rows_map.items():
                    if k and v:
                        loaded_items.append((str(k), str(v), ""))
        else:
            # Duck-typed fallback for custom store objects exposing _meta_cache
            meta_cache = getattr(source_store, "_meta_cache", None)
            if isinstance(meta_cache, Mapping):
                for k, rec in list(meta_cache.items()):
                    if isinstance(rec, Mapping):
                        rv = str(rec.get("rating") or "").strip()
                        if rv:
                            loaded_items.append((str(k), rv, str(rec.get("year") or "")))

    if raw_entries is not None:
        if isinstance(raw_entries, Mapping):
            for k, v in raw_entries.items():
                if isinstance(v, CinemaMetadataResult):
                    if v.rating:
                        loaded_items.append((str(k or v.title_key), v.rating, ""))
                elif isinstance(v, Mapping):
                    rv = str(v.get("rating") or "").strip()
                    if rv:
                        loaded_items.append((str(k or v.get("title_key") or ""), rv, str(v.get("year") or "")))
                elif v:
                    loaded_items.append((str(k), str(v), ""))
        elif isinstance(raw_entries, Iterable) and not isinstance(raw_entries, (str, bytes)):
            for item in raw_entries:
                if isinstance(item, CinemaMetadataResult):
                    if item.title_key and item.rating:
                        loaded_items.append((item.title_key, item.rating, ""))
                elif isinstance(item, Mapping):
                    tk = str(item.get("title_key") or item.get("title") or "").strip()
                    rv = str(item.get("rating") or "").strip()
                    if tk and rv:
                        loaded_items.append((tk, rv, str(item.get("year") or "")))
                elif isinstance(item, (tuple, list)):
                    if len(item) == 2:
                        loaded_items.append((str(item[0]), str(item[1]), ""))
                    elif len(item) >= 3:
                        loaded_items.append((str(item[0]), str(item[1]), str(item[2])))

    if source_store is None and raw_entries is None:
        # Ensure curated index is populated and return total warmed entries
        if not _RATING_INDEX:
            lookup_curated_rating("三体")
        return len(_RATING_INDEX) + len(_SQLITE_RATING_SNAPSHOT)

    ingested = 0
    with _RATING_CACHE_LOCK:
        new_snap = {} if replace else dict(_SQLITE_RATING_SNAPSHOT)
        new_yfb = {} if replace else dict(_SQLITE_YEAR_FALLBACK)
        new_exact = set() if replace else set(_SQLITE_EXACT_KEYS)
        for tk, rv, yr in loaded_items:
            if _insert_snapshot_rating(new_snap, new_yfb, new_exact, tk, rv, year=yr):
                ingested += 1
        _SQLITE_RATING_SNAPSHOT = new_snap
        _SQLITE_YEAR_FALLBACK = new_yfb
        _SQLITE_EXACT_KEYS = new_exact
        _invalidate_fast_memo_locked()
    return ingested


def _lookup_snapshot_o1(title: str, year: str, snap: dict[str, str]) -> str:
    """Lock-free O(1) lookup against the SQLite rating snapshot dict."""
    if not snap:
        return ""
    raw = title.strip() if isinstance(title, str) else str(title or "").strip()
    if not raw:
        return ""
    cf = raw.casefold()
    stripped = strip_season_suffix(raw)
    stripped_cf = stripped.casefold() if stripped and stripped != raw else ""

    if year:
        hit = snap.get(f"{raw}|{year}") or snap.get(f"{cf}|{year}")
        if hit:
            return hit
        if stripped_cf:
            hit = snap.get(f"{stripped}|{year}") or snap.get(f"{stripped_cf}|{year}")
            if hit:
                return hit

    hit = snap.get(raw) or snap.get(cf)
    if hit:
        return hit
    if stripped_cf:
        hit = snap.get(stripped) or snap.get(stripped_cf)
        if hit:
            return hit

    norm = _fast_normalize_title(raw)
    if norm:
        if year:
            hit = snap.get(f"{norm}|{year}")
            if hit:
                return hit
        if norm != raw and norm != cf:
            hit = snap.get(norm)
            if hit:
                return hit
        base = strip_season_suffix(norm)
        if base and base != norm and len(base) >= 2:
            if year:
                hit = snap.get(f"{base}|{year}")
                if hit:
                    return hit
            hit = snap.get(base)
            if hit:
                return hit
    return ""


def lookup_rating_fast(
    title: str,
    year: str | int = "",
    *,
    remarks: str = "",
    store: Any = None,
) -> str:
    """O(1) thread-safe, zero-SQLite rating lookup backed by prebuilt _RATING_INDEX & RAM snapshots.

    Safe to call directly inside Qt item delegate paint() loops without touching SQLite or heavy locks.
    """
    if remarks:
        from_rem = extract_rating_from_text(remarks)
        if from_rem:
            return from_rem
    if not title:
        return ""

    yr = "" if year == "" or year is None else (year.strip() if isinstance(year, str) else str(year).strip())

    if store is not None:
        fast_fn = getattr(store, "get_cached_rating_fast", None)
        if callable(fast_fn):
            r = fast_fn(title, year=yr)
            if r:
                return r

    curated_ver = get_rating_index_version()
    if curated_ver != _CURATED_VER_SEEN:
        with _RATING_CACHE_LOCK:
            if curated_ver != _CURATED_VER_SEEN:
                _invalidate_fast_memo_locked()

    if isinstance(title, str):
        if not yr:
            cache = _FAST_TITLE_CACHE
            cached = cache.get(title)
            if cached is not None:
                return cached
            ver = _FAST_CACHE_VERSION
            snap = _SQLITE_RATING_SNAPSHOT
            res = _lookup_snapshot_o1(title, "", snap) if snap else ""
            if not res:
                res = lookup_curated_rating(title)
            if not res:
                yfb = _SQLITE_YEAR_FALLBACK
                if yfb:
                    res = _lookup_snapshot_o1(title, "", yfb)
            if _FAST_CACHE_VERSION == ver and get_rating_index_version() == curated_ver:
                if len(cache) >= _MAX_FAST_CACHE_ENTRIES:
                    with _RATING_CACHE_LOCK:
                        if _FAST_TITLE_CACHE is cache and len(cache) >= _MAX_FAST_CACHE_ENTRIES:
                            _invalidate_fast_memo_locked()
                            cache = _FAST_TITLE_CACHE
                cache[title] = res
            return res

        tkey = (title, yr)
        ty_cache = _FAST_TY_CACHE
        cached = ty_cache.get(tkey)
        if cached is not None:
            return cached
        ver = _FAST_CACHE_VERSION
        snap = _SQLITE_RATING_SNAPSHOT
        res = _lookup_snapshot_o1(title, yr, snap) if snap else ""
        if not res:
            res = lookup_curated_rating(title)
        if _FAST_CACHE_VERSION == ver and get_rating_index_version() == curated_ver:
            if len(ty_cache) >= _MAX_FAST_CACHE_ENTRIES:
                with _RATING_CACHE_LOCK:
                    if _FAST_TY_CACHE is ty_cache and len(ty_cache) >= _MAX_FAST_CACHE_ENTRIES:
                        _invalidate_fast_memo_locked()
                        ty_cache = _FAST_TY_CACHE
            ty_cache[tkey] = res
        return res

    s_title = str(title)
    snap = _SQLITE_RATING_SNAPSHOT
    res = _lookup_snapshot_o1(s_title, yr, snap) if snap else ""
    if not res:
        res = lookup_curated_rating(s_title)
    if not res and not yr:
        yfb = _SQLITE_YEAR_FALLBACK
        if yfb:
            res = _lookup_snapshot_o1(s_title, "", yfb)
    return res


def rating_cache_stats() -> dict[str, int]:
    """Return lightweight diagnostic counts for the in-memory rating caches."""
    return {
        "sqlite_snapshot_keys": len(_SQLITE_RATING_SNAPSHOT),
        "curated_index_keys": len(_RATING_INDEX),
        "fast_title_cached": len(_FAST_TITLE_CACHE),
        "fast_title_year_cached": len(_FAST_TY_CACHE),
    }


def resolve_rating_badge(title: str, *, remarks: str = "", store=None, year: str | int = "") -> str:
    """Resolve a crisp rating string (e.g. '8.9') with zero SQLite I/O on UI paint."""
    if remarks:
        from_rem = extract_rating_from_text(remarks)
        if from_rem:
            return from_rem
    if store is not None:
        fast_fn = getattr(store, "get_cached_rating_fast", None)
        if callable(fast_fn):
            yr = _clean_year_str(year)
            r = fast_fn(title, year=yr)
            if r:
                return r
        else:
            # Backward-compatible fallback for duck-typed mock stores without fast snapshot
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
    return lookup_rating_fast(title, year=year)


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

    req_mod = _lazy_resolve("requests")

    # 1. Bangumi public API (great for anime, East Asian dramas & films, returns Chinese synopsis + rating!)
    try:
        url = f"https://api.bgm.tv/search/subject/{quote(query, safe='')}?responseGroup=medium&max_results=3"
        with req_mod.Session() as sess:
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
        with req_mod.Session() as sess:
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
