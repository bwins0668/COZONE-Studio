"""Netdisk keyword watch subscriptions (auto-track anime, series, and green software releases)."""
from __future__ import annotations

from dataclasses import asdict, dataclass, replace
import json
import os
from pathlib import Path
import time
from typing import Callable, Iterable
import uuid

from .netdisk_search_adapters import search_netdisk_sources
from .netdisk_search_models import (
    ALL_NETDISK_FILTER_PLATFORMS,
    VALIDITY_EXPIRED,
    NetdiskFilterOptions,
    NetdiskHit,
    NetdiskSource,
    filter_and_sort_netdisk_hits,
    rank_netdisk_hits,
)
from .settings import app_dir

WATCH_FILENAME = "keyword_watches.json"
MAX_WATCHES = 64
MAX_SEEN_KEYS = 400
MAX_NEW_HITS = 40


@dataclass(frozen=True)
class KeywordWatch:
    id: str
    keyword: str
    platforms: tuple[str, ...] = ALL_NETDISK_FILTER_PLATFORMS
    enabled: bool = True
    seen_keys: tuple[str, ...] = ()
    new_hits: tuple[dict, ...] = ()
    last_checked: float = 0.0
    last_error: str = ""
    format_filter: str = ""
    min_size_bytes: int = 0
    max_size_bytes: int = 0
    max_age_days: int = 0
    exclude_expired: bool = True
    require_alive: bool = False
    auto_download: bool = False

    @property
    def unread_count(self) -> int:
        return len(self.new_hits)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["platforms"] = list(self.platforms)
        d["seen_keys"] = list(self.seen_keys)[-MAX_SEEN_KEYS:]
        d["new_hits"] = list(self.new_hits)[:MAX_NEW_HITS]
        return d

    @classmethod
    def from_dict(cls, raw: dict) -> "KeywordWatch":
        if not isinstance(raw, dict):
            raise ValueError("关键词追更项必须是对象")
        wid = str(raw.get("id") or "").strip() or f"kw_{uuid.uuid4().hex[:8]}"
        kw = str(raw.get("keyword") or "").strip()
        if not kw:
            raise ValueError("关键词不能为空")
        plats = tuple(
            str(p).strip().lower()
            for p in (raw.get("platforms") or ALL_NETDISK_FILTER_PLATFORMS)
            if str(p).strip()
        )
        seen = tuple(str(k) for k in (raw.get("seen_keys") or ()) if str(k).strip())[-MAX_SEEN_KEYS:]
        nh = tuple(h for h in (raw.get("new_hits") or ()) if isinstance(h, dict))[:MAX_NEW_HITS]
        return cls(
            id=wid[:64],
            keyword=kw[:100],
            platforms=plats or ALL_NETDISK_FILTER_PLATFORMS,
            enabled=bool(raw.get("enabled", True)),
            seen_keys=seen,
            new_hits=nh,
            last_checked=float(raw.get("last_checked", 0.0) or 0.0),
            last_error=str(raw.get("last_error") or "")[:200],
            format_filter=str(raw.get("format_filter") or "").strip().lower()[:32],
            min_size_bytes=max(0, int(raw.get("min_size_bytes", 0) or 0)),
            max_size_bytes=max(0, int(raw.get("max_size_bytes", 0) or 0)),
            max_age_days=max(0, int(raw.get("max_age_days", 0) or 0)),
            exclude_expired=bool(raw.get("exclude_expired", True)),
            require_alive=bool(raw.get("require_alive", False)),
            auto_download=bool(raw.get("auto_download", False)),
        )


class KeywordWatchStore:
    """Persists user netdisk keyword watches in %APPDATA%\\COZONE\\keyword_watches.json."""

    def __init__(self, base_dir: Path | None = None):
        self._dir = Path(base_dir) if base_dir is not None else app_dir()

    @property
    def path(self) -> Path:
        return self._dir / WATCH_FILENAME

    def load(self) -> tuple[KeywordWatch, ...]:
        if not self.path.is_file():
            return ()
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            rows = raw.get("watches") if isinstance(raw, dict) else raw
            if not isinstance(rows, list):
                return ()
            out: list[KeywordWatch] = []
            seen: set[str] = set()
            for r in rows:
                try:
                    w = KeywordWatch.from_dict(r)
                except (ValueError, TypeError):
                    continue
                if w.id not in seen:
                    seen.add(w.id)
                    out.append(w)
                    if len(out) >= MAX_WATCHES:
                        break
            return tuple(out)
        except Exception:
            return ()

    def save(self, watches: Iterable[KeywordWatch]) -> bool:
        items = list(watches)[:MAX_WATCHES]
        payload = {"schema": 1, "watches": [w.to_dict() for w in items]}
        try:
            self._dir.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.path)
            return True
        except OSError:
            return False

    def add_keyword(
        self,
        keyword: str,
        *,
        platforms: tuple[str, ...] = ALL_NETDISK_FILTER_PLATFORMS,
        initial_hits: Iterable[NetdiskHit] = (),
        format_filter: str = "",
        min_size_bytes: int = 0,
        max_size_bytes: int = 0,
        max_age_days: int = 0,
        exclude_expired: bool = True,
        require_alive: bool = False,
        auto_download: bool = False,
    ) -> tuple[KeywordWatch, bool]:
        """Add a keyword watch (or return existing one). Returns (watch, created)."""
        kw = (keyword or "").strip()[:100]
        if not kw:
            raise ValueError("请输入要追更的关键词")
        cur = list(self.load())
        for w in cur:
            if w.keyword.lower() == kw.lower():
                return w, False
        seen = tuple(dict.fromkeys(h.key for h in initial_hits if getattr(h, "key", "")))[-MAX_SEEN_KEYS:]
        item = KeywordWatch(
            id=f"kw_{uuid.uuid4().hex[:8]}",
            keyword=kw,
            platforms=platforms or ALL_NETDISK_FILTER_PLATFORMS,
            seen_keys=seen,
            last_checked=time.time() if seen else 0.0,
            format_filter=str(format_filter or "").strip().lower()[:32],
            min_size_bytes=max(0, int(min_size_bytes or 0)),
            max_size_bytes=max(0, int(max_size_bytes or 0)),
            max_age_days=max(0, int(max_age_days or 0)),
            exclude_expired=bool(exclude_expired),
            require_alive=bool(require_alive),
            auto_download=bool(auto_download),
        )
        cur.insert(0, item)
        self.save(cur)
        return item, True

    def upsert(self, watch: KeywordWatch) -> None:
        cur = [w for w in self.load() if w.id != watch.id]
        cur.insert(0, watch)
        self.save(cur)

    def remove(self, watch_id: str) -> bool:
        return self.remove_many((watch_id,)) > 0

    def remove_many(self, watch_ids) -> int:
        targets = {str(w) for w in (watch_ids or ()) if str(w)}
        if not targets:
            return 0
        cur = list(self.load())
        nxt = [w for w in cur if w.id not in targets]
        removed = len(cur) - len(nxt)
        if removed <= 0:
            return 0
        return removed if self.save(nxt) else 0

    def mark_read(self, watch_id: str) -> bool:
        return self.mark_read_many((watch_id,)) > 0

    def mark_read_many(self, watch_ids) -> int:
        targets = {str(w) for w in (watch_ids or ()) if str(w)}
        if not targets:
            return 0
        cur = list(self.load())
        changed = 0
        out: list[KeywordWatch] = []
        for w in cur:
            if w.id in targets and w.new_hits:
                out.append(replace(w, new_hits=()))
                changed += 1
            else:
                out.append(w)
        if not changed:
            return 0
        return changed if self.save(out) else 0


def check_keyword_watch(
    watch: KeywordWatch,
    sources: Iterable[NetdiskSource],
    *,
    proxy: str | None = None,
    timeout: float = 18.0,
    fetcher: Callable | None = None,
    probe_fn: Callable | None = None,
    now: float | None = None,
) -> tuple[KeywordWatch, int]:
    """Query netdisk sources for ``watch``, filter by criteria/live checks, and collect valid unseen hits."""
    ts = time.time() if now is None else float(now)
    try:
        hits, _states = search_netdisk_sources(
            list(sources),
            watch.keyword,
            platforms=watch.platforms,
            proxy=proxy,
            timeout=timeout,
            fetcher=fetcher,
        )
    except Exception as exc:
        return replace(watch, last_checked=ts, last_error=str(exc)[:180]), 0

    filtered = filter_and_sort_netdisk_hits(
        hits,
        NetdiskFilterOptions(
            hide_expired=bool(watch.exclude_expired),
            format_filter=watch.format_filter,
            min_size_bytes=watch.min_size_bytes or None,
            max_size_bytes=watch.max_size_bytes or None,
            include_unknown_size=(watch.min_size_bytes == 0 and watch.max_size_bytes == 0),
            max_age_days=watch.max_age_days or None,
            include_unknown_date=(watch.max_age_days == 0),
            now_ts=ts,
        ),
    )
    ranked = rank_netdisk_hits(filtered)
    seen_set = set(watch.seen_keys)
    fresh = [h for h in ranked if h.key and h.key not in seen_set]

    checked_fresh: list[NetdiskHit] = []
    discarded_keys: list[str] = []
    if fresh and (probe_fn is not None or watch.require_alive or (watch.exclude_expired and fetcher is None)):
        from .share_probe import probe_netdisk_hit

        for h in fresh[:12]:
            if h.platform == "bt":
                checked_fresh.append(h)
                continue
            try:
                if probe_fn is not None:
                    res = probe_fn(h)
                    h2 = res.apply_to_hit(h) if hasattr(res, "apply_to_hit") else h.with_validity(str(res))
                else:
                    h2 = probe_netdisk_hit(h, proxy=proxy, timeout=min(timeout, 6.0)).apply_to_hit(h)
            except Exception:
                h2 = h
            if h2.validity == VALIDITY_EXPIRED or h2.availability_tier == "L4":
                discarded_keys.append(h.key)
                continue
            if watch.require_alive and h2.validity != "valid":
                continue
            checked_fresh.append(h2)
    else:
        checked_fresh = [h for h in fresh if not (watch.exclude_expired and (h.validity == VALIDITY_EXPIRED or h.availability_tier == "L4"))]
        discarded_keys = [h.key for h in fresh if h.validity == VALIDITY_EXPIRED or h.availability_tier == "L4"]

    merged_seen = tuple(dict.fromkeys([*watch.seen_keys, *(h.key for h in checked_fresh), *discarded_keys]))[-MAX_SEEN_KEYS:]
    # Preserve existing unread items while prepending newly discovered ones
    existing_new = list(watch.new_hits)
    existing_keys = {str(x.get("url") or "") for x in existing_new}
    added_dicts = [h.to_dict() for h in checked_fresh if h.url not in existing_keys]
    combined_new = tuple((added_dicts + existing_new)[:MAX_NEW_HITS])
    updated = replace(
        watch,
        seen_keys=merged_seen,
        new_hits=combined_new,
        last_checked=ts,
        last_error="",
    )
    return updated, len(added_dicts)
