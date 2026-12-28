"""Netdisk keyword watch subscriptions (auto-track anime, series, and software releases)."""
from __future__ import annotations

from dataclasses import asdict, dataclass, replace
import importlib
import json
from pathlib import Path
import re
import time
from typing import Any, Callable, Iterable
import uuid

from . import durable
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

_LAZY_EXPORTS: dict[str, tuple[str, str | None]] = {
    "search_netdisk_sources": (".netdisk_search_adapters", "search_netdisk_sources"),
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

WATCH_FILENAME = "keyword_watches.json"
MAX_WATCHES = 64
MAX_SEEN_KEYS = 400
MAX_NEW_HITS = 40
MAX_REGEX_LENGTH = 256


@dataclass(frozen=True)
class RegexValidationResult:
    """Outcome of validating a user-supplied keyword/title/exclude regular expression."""

    pattern: str
    valid: bool
    compiled: re.Pattern[str] | None = None
    error: str = ""
    fallback_literal: str = ""


def validate_regex(pattern: str, *, flags: int = re.IGNORECASE) -> RegexValidationResult:
    """Safely validate and compile a regex pattern; never raises ``re.error``."""
    raw = str(pattern or "")
    if not raw:
        return RegexValidationResult(pattern="", valid=True, compiled=None, error="", fallback_literal="")
    if len(raw) > MAX_REGEX_LENGTH:
        return RegexValidationResult(
            pattern=raw[:MAX_REGEX_LENGTH],
            valid=False,
            compiled=None,
            error=f"正则表达式过长（上限 {MAX_REGEX_LENGTH} 字符）",
            fallback_literal=raw[:MAX_REGEX_LENGTH],
        )
    try:
        compiled = re.compile(raw, flags)
    except re.error as exc:
        return RegexValidationResult(
            pattern=raw,
            valid=False,
            compiled=None,
            error=f"无效正则表达式：{exc}",
            fallback_literal=raw,
        )
    return RegexValidationResult(pattern=raw, valid=True, compiled=compiled, error="", fallback_literal="")


def parse_keyword_pattern(keyword: str, *, use_regex: bool = False) -> tuple[str, bool]:
    """Extract effective pattern text and whether regex mode is active for ``keyword``."""
    raw = str(keyword or "").strip()
    if use_regex:
        return raw, True
    low = raw.lower()
    if low.startswith("re:"):
        return raw[3:].strip(), True
    if low.startswith("regex:"):
        return raw[6:].strip(), True
    if len(raw) >= 2 and raw.startswith("/") and raw.endswith("/"):
        return raw[1:-1], True
    return raw, False


def validate_watch_patterns(
    keyword: str,
    *,
    use_regex: bool = False,
    title_regex: str = "",
    exclude_regex: str = "",
) -> list[RegexValidationResult]:
    """Validate all active regex fields for a keyword watch without raising."""
    results: list[RegexValidationResult] = []
    kw_pat, is_re = parse_keyword_pattern(keyword, use_regex=use_regex)
    if is_re and kw_pat:
        results.append(validate_regex(kw_pat))
    if str(title_regex or "").strip():
        results.append(validate_regex(str(title_regex).strip()))
    if str(exclude_regex or "").strip():
        results.append(validate_regex(str(exclude_regex).strip()))
    return results


def compile_safe_matcher(
    pattern: str,
    *,
    is_regex: bool = True,
    fallback_to_literal: bool = True,
) -> tuple[Callable[[str], bool], RegexValidationResult]:
    """Build a total predicate for hit text with safe literal/no-op fallback on malformed regex."""
    raw = str(pattern or "")
    if not raw:
        return (lambda _text: True), RegexValidationResult(pattern="", valid=True)
    if not is_regex:
        needle = raw.casefold()
        return (lambda text, n=needle: n in (text or "").casefold()), RegexValidationResult(pattern=raw, valid=True)

    res = validate_regex(raw)
    if res.valid and res.compiled is not None:
        pat = res.compiled
        return (lambda text, p=pat: bool(p.search(text or ""))), res
    if fallback_to_literal:
        needle = (res.fallback_literal or raw).casefold()
        return (lambda text, n=needle: n in (text or "").casefold()), res
    return (lambda _text: False), res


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
    use_regex: bool = False
    title_regex: str = ""
    exclude_regex: str = ""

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
            use_regex=bool(raw.get("use_regex", False)),
            title_regex=str(raw.get("title_regex") or "").strip()[:MAX_REGEX_LENGTH],
            exclude_regex=str(raw.get("exclude_regex") or "").strip()[:MAX_REGEX_LENGTH],
        )


class KeywordWatchStore:
    """Persists user netdisk keyword watches atomically via ``durable`` in %APPDATA%\\COZONE\\keyword_watches.json."""

    def __init__(self, base_dir: Path | None = None):
        self._dir = Path(base_dir) if base_dir is not None else app_dir()
        self.read_only: bool = False
        self.last_save_error: str = ""

    @property
    def path(self) -> Path:
        return self._dir / WATCH_FILENAME

    def load(self) -> tuple[KeywordWatch, ...]:
        res = durable.read_json(self.path, expect=(dict, list))
        self.read_only = res.source == "locked"
        if res.data is None:
            return ()
        rows = res.data.get("watches") if isinstance(res.data, dict) else res.data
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

    def save(self, watches: Iterable[KeywordWatch]) -> bool:
        if self.read_only:
            self.last_save_error = "关键词追更状态文件被占用，当前只读"
            return False
        items = list(watches)[:MAX_WATCHES]
        payload = {"schema": 1, "watches": [w.to_dict() for w in items]}
        try:
            durable.atomic_write_text(
                self.path,
                json.dumps(payload, ensure_ascii=False, indent=2),
                keep_bak=0,
            )
            self.last_save_error = ""
            return True
        except OSError as exc:
            self.last_save_error = durable.describe(exc)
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
        use_regex: bool = False,
        title_regex: str = "",
        exclude_regex: str = "",
        strict_regex: bool = False,
    ) -> tuple[KeywordWatch, bool]:
        """Add a keyword watch (or return existing one). Returns (watch, created)."""
        kw = (keyword or "").strip()[:100]
        if not kw:
            raise ValueError("请输入要追更的关键词")
        t_re = str(title_regex or "").strip()[:MAX_REGEX_LENGTH]
        e_re = str(exclude_regex or "").strip()[:MAX_REGEX_LENGTH]
        if strict_regex:
            for vr in validate_watch_patterns(kw, use_regex=bool(use_regex), title_regex=t_re, exclude_regex=e_re):
                if not vr.valid:
                    raise ValueError(vr.error)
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
            use_regex=bool(use_regex),
            title_regex=t_re,
            exclude_regex=e_re,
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


def _hit_match_blob(hit: NetdiskHit) -> str:
    return f"{hit.title} {hit.channel} {hit.source_name}".strip()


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
    """Query netdisk sources for ``watch``, safely isolating malformed regexes, and collect valid unseen hits."""
    ts = time.time() if now is None else float(now)

    kw_pat, kw_is_regex = parse_keyword_pattern(watch.keyword, use_regex=bool(getattr(watch, "use_regex", False)))
    regex_errors: list[str] = []

    kw_matcher: Callable[[str], bool] | None = None
    if kw_is_regex and kw_pat:
        kw_matcher, kw_res = compile_safe_matcher(kw_pat, is_regex=True, fallback_to_literal=True)
        if not kw_res.valid:
            regex_errors.append(f"关键词正则降级为字面匹配（{kw_res.error}）")

    title_re = str(getattr(watch, "title_regex", "") or "").strip()
    title_matcher: Callable[[str], bool] | None = None
    if title_re:
        title_matcher, title_res = compile_safe_matcher(title_re, is_regex=True, fallback_to_literal=True)
        if not title_res.valid:
            regex_errors.append(f"标题正则降级为字面匹配（{title_res.error}）")

    excl_re = str(getattr(watch, "exclude_regex", "") or "").strip()
    excl_matcher: Callable[[str], bool] | None = None
    if excl_re:
        excl_matcher, excl_res = compile_safe_matcher(excl_re, is_regex=True, fallback_to_literal=False)
        if not excl_res.valid:
            regex_errors.append(f"排除正则已跳过（{excl_res.error}）")

    search_query = kw_pat if (kw_is_regex and kw_pat) else watch.keyword
    try:
        search_fn = _lazy_resolve("search_netdisk_sources")
        hits, _states = search_fn(
            list(sources),
            search_query,
            platforms=watch.platforms,
            proxy=proxy,
            timeout=timeout,
            fetcher=fetcher,
        )
    except Exception as exc:
        err_parts = [*regex_errors, str(exc)]
        return replace(watch, last_checked=ts, last_error="；".join(p for p in err_parts if p)[:180]), 0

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

    if kw_matcher is not None or title_matcher is not None or excl_matcher is not None:
        matched: list[NetdiskHit] = []
        for h in filtered:
            blob = _hit_match_blob(h)
            try:
                if kw_matcher is not None and not kw_matcher(blob):
                    continue
                if title_matcher is not None and not title_matcher(blob):
                    continue
                if excl_matcher is not None and excl_matcher(blob):
                    continue
            except Exception as exc:  # noqa: BLE001 - isolate any matcher error to this hit
                regex_errors.append(f"匹配异常：{exc}")
                continue
            matched.append(h)
        filtered = tuple(matched)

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
        checked_fresh = [
            h for h in fresh
            if not (watch.exclude_expired and (h.validity == VALIDITY_EXPIRED or h.availability_tier == "L4"))
        ]
        discarded_keys = [h.key for h in fresh if h.validity == VALIDITY_EXPIRED or h.availability_tier == "L4"]

    merged_seen = tuple(dict.fromkeys([*watch.seen_keys, *(h.key for h in checked_fresh), *discarded_keys]))[-MAX_SEEN_KEYS:]
    # Preserve existing unread items while prepending newly discovered ones
    existing_new = list(watch.new_hits)
    existing_keys = {str(x.get("url") or "") for x in existing_new}
    added_dicts = [h.to_dict() for h in checked_fresh if h.url not in existing_keys]
    combined_new = tuple((added_dicts + existing_new)[:MAX_NEW_HITS])
    err_summary = "；".join(dict.fromkeys(regex_errors))[:200] if regex_errors else ""
    updated = replace(
        watch,
        seen_keys=merged_seen,
        new_hits=combined_new,
        last_checked=ts,
        last_error=err_summary,
    )
    return updated, len(added_dicts)


def check_keyword_watches(
    watches: Iterable[KeywordWatch],
    sources: Iterable[NetdiskSource],
    *,
    proxy: str | None = None,
    timeout: float = 18.0,
    fetcher: Callable | None = None,
    probe_fn: Callable | None = None,
    now: float | None = None,
    skip_disabled: bool = True,
) -> list[tuple[KeywordWatch, int]]:
    """Run a check pass over multiple watches, isolating per-watch errors so one bad regex never aborts the pass."""
    ts = time.time() if now is None else float(now)
    src_list = list(sources)
    out: list[tuple[KeywordWatch, int]] = []
    for watch in watches:
        if skip_disabled and not watch.enabled:
            continue
        try:
            updated, added_n = check_keyword_watch(
                watch,
                src_list,
                proxy=proxy,
                timeout=timeout,
                fetcher=fetcher,
                probe_fn=probe_fn,
                now=ts,
            )
            out.append((updated, added_n))
        except Exception as exc:  # noqa: BLE001 - strict per-watch error isolation
            out.append((replace(watch, last_checked=ts, last_error=f"检查异常：{exc}"[:200]), 0))
    return out
