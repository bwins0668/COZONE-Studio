"""Core data models, title normalization & MacCMS route parsers for COZONE Cinema."""
from __future__ import annotations

from dataclasses import dataclass, replace
import re
from urllib.parse import urlsplit

CINEMA_SOURCE_KINDS: tuple[str, ...] = (
    "rrdynb_catalog",
    "hot_aggregator",
    "maccms_json",
    "m3u_playlist",
    "archive_open",
)

CINEMA_SOURCE_KIND_LABELS: dict[str, str] = {
    "rrdynb_catalog": "精选片单站（目录发现 + 自动匹配高清源）",
    "hot_aggregator": "热播片单聚合",
    "maccms_json": "标准高清播源（免登直播）",
    "m3u_playlist": "在线播单源（M3U 直链）",
    "archive_open": "公共领域经典影库（免登公版）",
}

_DIRECT_STREAM_EXTS: tuple[str, ...] = (
    ".m3u8",
    ".mp4",
    ".mkv",
    ".webm",
    ".mov",
    ".m4v",
    ".ts",
    ".flv",
)

_EP_NUM_RE = re.compile(
    r"(?:第\s*(\d{1,4})\s*[集话話期]|(?:s\d{1,2})?e(?:p)?\s*(\d{1,4})|\b(\d{1,4})\b)",
    re.I,
)
_YEAR_RE = re.compile(r"\b((?:19|20)\d{2})\b")
_SEASON_RE = re.compile(r"(?:第\s*([一二三四五六七八九十\d]{1,2})\s*季|season\s*(\d{1,2})|\bS0?(\d{1,2})\b)", re.I)
_JUNK_SUFFIX_RE = re.compile(
    r"(?:百度云(?:网盘)?|百度网盘|夸克(?:网盘)?|阿里(?:云盘)?|迅雷(?:云盘)?|网盘资源|高清下载|免费下载|国语中字|双语字幕|未删减版?)",
    re.I,
)
_NORM_STRIP_RE = re.compile(
    r"(?:[\(（\[【].*?[\)）\]】]|HD|BD|1080p|2160p|4K|720p|TC|TS|国语|粤语|中字|双语|未删减|完整版|高清|蓝光)",
    re.I,
)
_NON_WORD_RE = re.compile(r"[^\w\u4e00-\u9fff]+")
_CN_NUM_MAP = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
_T2S_TABLE = str.maketrans(
    "強國劇動進擊俠龍傳說風雲戰愛夢時間與無雙獨長開門東車馬鳥魚紅藍綠黃銀鐵鋼劍殺靈魂聖學園戀記錄號隊線總結終極樂聲視聽見親寶貝飛機電腦網遊戲",
    "强国剧动进击侠龙传说风云战爱梦时间与无双独长开门东车马鸟鱼红蓝绿黄银铁钢剑杀灵魂圣学园恋记录号队线总结终极乐声视听见亲宝贝飞机电脑网游戏",
)


def fold_trad_to_simp(text: str) -> str:
    return str(text or "").translate(_T2S_TABLE)


@dataclass(frozen=True)
class CinemaSource:
    """One configurable selectable catalog site or login-free VOD resolver node."""

    id: str
    name: str
    kind: str
    endpoint: str
    enabled: bool = True
    needs_proxy: bool = False
    note: str = ""
    headers: tuple[tuple[str, str], ...] = ()
    is_builtin: bool = False
    role: str = "both"  # "catalog" | "resolver" | "both"


@dataclass(frozen=True)
class CinemaCategory:
    """One browsable channel/category returned by a cinema site adapter."""

    id: str
    name: str
    source_id: str = ""


@dataclass(frozen=True)
class PlayEpisode:
    """A single playable episode or movie stream."""

    name: str
    url: str
    index: int = 0


@dataclass(frozen=True)
class PlayRoute:
    """One verified direct playback route containing ordered episodes."""

    name: str
    source_id: str
    source_name: str
    episodes: tuple[PlayEpisode, ...] = ()
    is_direct_stream: bool = True
    quality: str = ""
    latency_ms: int = 0


@dataclass(frozen=True)
class CinemaItem:
    """Unified movie/series/anime card across all cinema site adapters."""

    key: str
    title: str
    source_id: str
    source_name: str
    vod_id: str = ""
    poster_url: str = ""
    year: str = ""
    area: str = ""
    category: str = ""
    remarks: str = ""
    actor: str = ""
    director: str = ""
    summary: str = ""
    detail_url: str = ""
    routes: tuple[PlayRoute, ...] = ()
    download_links: tuple[str, ...] = ()

    @property
    def playable(self) -> bool:
        return any(bool(rt.episodes) for rt in self.routes)


def extract_year(text: str) -> str:
    m = _YEAR_RE.search(str(text or ""))
    return m.group(1) if m else ""


def extract_season(text: str) -> int:
    m = _SEASON_RE.search(str(text or ""))
    if not m:
        return 0
    for grp in m.groups():
        if grp:
            if grp.isdigit():
                return int(grp)
            return _CN_NUM_MAP.get(grp, 0)
    return 0


def clean_cinema_title(raw_title: str) -> str:
    """Clean noisy catalog titles such as '《空枪》百度云网盘夸克' or '欢迎来龙餐馆 (2026)'."""
    s = str(raw_title or "").strip()
    if not s:
        return ""
    s = s.replace("《", "").replace("》", "")
    s = _JUNK_SUFFIX_RE.sub("", s)
    s = re.sub(r"\s*[\(（](?:19|20)\d{2}[\)）]\s*$", "", s).strip()
    return re.sub(r"\s+", " ", s).strip()


def extract_search_queries(raw_title: str) -> list[str]:
    """Generate ordered high-precision search queries from a catalog title (e.g., rrdynb titles).

    Examples:
      '甜豌豆 第二季 Sweetpea Season 2 (2026)' -> ['甜豌豆 第二季', '甜豌豆第二季', '甜豌豆']
      'JOJO的奇妙冒险第七季' -> ['JOJO的奇妙冒险第七季', 'JOJO的奇妙冒险 第七季', 'JOJO的奇妙冒险']
      '美食强人 美食強人 (2026)' -> ['美食强人']
      '《空枪》百度云网盘夸克' -> ['空枪']
    """
    cleaned = clean_cinema_title(raw_title)
    if not cleaned:
        return []
    out: list[str] = []

    def _add(q: str) -> None:
        q = re.sub(r"\s+", " ", q).strip(" -·:：/\\")
        if len(q) >= 2 and q not in out:
            out.append(q)

    # 1. Extract leading title block (allows Latin prefix like JOJO + CJK, plus optional 第X季)
    m_head = re.match(
        r"^([A-Za-z0-9]*[\u4e00-\u9fff][\u4e00-\u9fffA-Za-z0-9：:·\-]*(?:\s+第[一二三四五六七八九十\d]{1,2}[季部])?)",
        cleaned,
    )
    if m_head:
        head = m_head.group(1).strip()
        _add(head)
        compact = head.replace(" ", "")
        _add(compact)
        spaced_season = re.sub(r"(第[一二三四五六七八九十\d]{1,2}[季部])$", r" \1", compact)
        _add(spaced_season)
        no_season = re.sub(r"\s*第[一二三四五六七八九十\d]{1,2}[季部]$", "", head).strip()
        if no_season and no_season != head:
            _add(no_season)

    # 2. First whitespace-separated segment (handles '美食强人 美食強人')
    first_tok = cleaned.split(" ", 1)[0].strip()
    if first_tok:
        _add(first_tok)

    # 3. Full cleaned title if reasonably short
    if len(cleaned) <= 24:
        _add(cleaned)

    # 4. Fallback for pure non-CJK titles
    if not out:
        short = re.sub(r"\s*[\(（].*$", "", cleaned).strip()
        if short:
            out.append(short[:32])
    return out[:4]


def normalize_cinema_title(title: str) -> str:
    raw = fold_trad_to_simp(clean_cinema_title(title))
    if not raw:
        return ""
    cleaned = _NORM_STRIP_RE.sub("", raw)
    cleaned = _NON_WORD_RE.sub("", cleaned).lower().strip()
    return cleaned or _NON_WORD_RE.sub("", raw).lower().strip()


def title_match_score(target_title: str, cand_title: str, *, target_year: str = "", cand_year: str = "") -> int:
    """Return a strict relevance score (0 = reject, >= 60 = acceptable playable match)."""
    queries = extract_search_queries(target_title)
    cand_clean = clean_cinema_title(cand_title)
    cand_norm = normalize_cinema_title(cand_clean)
    if not cand_norm:
        return 0

    target_season = extract_season(target_title)
    cand_season = extract_season(cand_title)
    ty = extract_year(target_year) or extract_year(target_title)
    cy = extract_year(cand_year) or extract_year(cand_title)

    # Reject explicit season mismatch (e.g. Season 7 vs Season 1)
    if target_season > 0 and cand_season > 0 and target_season != cand_season:
        return 0
    # When target explicitly asks for Season >= 2 and candidate has NO season tag,
    # require matching release year (within 1 year) so Season 7 never matches Season 1!
    if target_season >= 2 and cand_season == 0:
        if not (ty and cy and abs(int(ty) - int(cy)) <= 1):
            return 0

    best = 0
    for q_idx, q in enumerate(queries):
        q_norm = normalize_cinema_title(q)
        if not q_norm:
            continue
        if q_norm == cand_norm:
            best = max(best, 100 - q_idx * 5)
        elif len(q_norm) >= 2 and cand_norm.startswith(q_norm) and len(cand_norm) <= len(q_norm) + 4:
            best = max(best, 85 - q_idx * 5)
        elif len(cand_norm) >= 2 and q_norm.startswith(cand_norm) and len(q_norm) <= len(cand_norm) + 4:
            best = max(best, 80 - q_idx * 5)

    if best < 60:
        return 0
    if ty and cy:
        diff = abs(int(ty) - int(cy))
        if diff == 0:
            best += 15
        elif diff == 1:
            best += 5
        elif diff >= 5:
            return 0
    return best


def make_item_key(title: str, year: str = "", fallback: str = "") -> str:
    queries = extract_search_queries(title)
    norm = normalize_cinema_title(queries[0] if queries else title)
    if not norm:
        norm = str(fallback or "").strip().lower()
    yr = extract_year(year) or extract_year(title)
    return f"{norm}|{yr}" if yr else norm


def is_direct_stream_url(url: str) -> bool:
    u = str(url or "").strip()
    if not u:
        return False
    sp = urlsplit(u)
    if sp.scheme.lower() not in ("http", "https") or not sp.netloc:
        return False
    low_path = (sp.path or "").lower()
    low_query = (sp.query or "").lower()
    if any(low_path.endswith(ext) for ext in _DIRECT_STREAM_EXTS):
        return True
    if ".m3u8" in low_path or ".mp4" in low_path or "m3u8" in low_query:
        return True
    return False


def episode_sort_key(name: str, fallback_idx: int) -> tuple[int, int, str]:
    m = _EP_NUM_RE.search(str(name or ""))
    if m:
        for grp in m.groups():
            if grp is not None:
                try:
                    return (0, int(grp), name)
                except ValueError:
                    pass
    return (1, fallback_idx, str(name or ""))


def extract_episode_number(name: str) -> int | None:
    """Extract semantic episode number (ignoring preview/trailer tags like '预告'/'花絮')."""
    txt = str(name or "").strip()
    if not txt or any(k in txt for k in ("预告", "先导", "花絮", "彩蛋", "特辑", "PV", "pv", "CM")):
        return None
    m = _EP_NUM_RE.search(txt)
    if not m:
        return None
    for grp in m.groups():
        if grp is not None:
            try:
                return int(grp)
            except ValueError:
                pass
    return None


def match_episode_index(
    episodes: tuple[PlayEpisode, ...],
    current_ep: PlayEpisode | None,
    fallback_idx: int = 0,
) -> int:
    """Semantically align the target episode when switching routes (avoids trailer/offset mismatch)."""
    if not episodes:
        return 0
    if current_ep is not None:
        cur_name = str(current_ep.name or "").strip()
        # 1. Exact normalized label match
        cur_low = cur_name.lower()
        for idx, ep in enumerate(episodes):
            if ep.name.strip().lower() == cur_low:
                return idx
        # 2. Semantic episode number match (e.g. '第05集' <-> 'EP5' <-> '05')
        want_num = extract_episode_number(cur_name)
        if want_num is not None:
            for idx, ep in enumerate(episodes):
                if extract_episode_number(ep.name) == want_num:
                    return idx
    return max(0, min(int(fallback_idx), len(episodes) - 1))


def find_episode_index(episodes: tuple[PlayEpisode, ...], current_ep: PlayEpisode | None) -> int | None:
    """Like :func:`match_episode_index` but returns ``None`` when the route lacks that episode."""
    if not episodes or current_ep is None:
        return None
    cur_name = str(current_ep.name or "").strip().lower()
    want_num = extract_episode_number(current_ep.name)
    for idx, ep in enumerate(episodes):
        if cur_name and ep.name.strip().lower() == cur_name:
            return idx
    if want_num is not None:
        for idx, ep in enumerate(episodes):
            if extract_episode_number(ep.name) == want_num:
                return idx
    return None


def rank_backup_routes(
    routes: tuple[PlayRoute, ...],
    current_ep: PlayEpisode | None,
    *,
    exclude=(),
    fallback_idx: int = 0,
    single_feature: bool = False,
) -> list[tuple[int, int]]:
    """Backup ``(route_idx, episode_idx)`` candidates, fastest measured latency first.

    Routes that do not carry the episode being watched are skipped (never silently fall back to a
    different episode). Only when the current episode has no identifiable label/number, or when
    playing a single-file feature (``single_feature``), positional fallback is used.
    """
    identifiable = current_ep is not None and extract_episode_number(current_ep.name) is not None
    ranked: list[tuple[tuple[int, int, int], int, int]] = []
    for idx, rt in enumerate(routes):
        if idx in exclude or not rt.episodes:
            continue
        ep_idx = find_episode_index(rt.episodes, current_ep)
        if ep_idx is None:
            if identifiable and not (single_feature and len(rt.episodes) == 1):
                continue
            ep_idx = match_episode_index(rt.episodes, current_ep, fallback_idx=fallback_idx)
        lat = int(getattr(rt, "latency_ms", 0) or 0)
        prio = (0, lat, idx) if lat > 0 else (1, 0, idx)
        ranked.append((prio, idx, ep_idx))
    ranked.sort(key=lambda entry: entry[0])
    return [(idx, ep_idx) for _prio, idx, ep_idx in ranked]


def adjacent_episode_index(episodes: tuple[PlayEpisode, ...], cur_idx: int, step: int) -> int | None:
    """Chronological next (``step=1``) / previous (``step=-1``) episode index; never wraps around.

    Numbered episodes are ordered by episode number regardless of list order. Positional
    neighbours are only used for unnumbered entries (or when the current one is unnumbered).
    """
    eps = episodes
    if not eps or not (0 <= cur_idx < len(eps)):
        return None
    cur_num = extract_episode_number(eps[cur_idx].name)
    if cur_num is not None:
        best_idx: int | None = None
        best_num: int | None = None
        for idx, ep in enumerate(eps):
            n = extract_episode_number(ep.name)
            if n is None or idx == cur_idx or (n - cur_num) * step <= 0:
                continue
            if best_num is None or abs(n - cur_num) < abs(best_num - cur_num):
                best_num = n
                best_idx = idx
        if best_idx is not None:
            return best_idx
        first_n = extract_episode_number(eps[0].name)
        last_n = extract_episode_number(eps[-1].name)
        direction = -step if (first_n is not None and last_n is not None and first_n > last_n) else step
        nb = cur_idx + direction
        if 0 <= nb < len(eps) and extract_episode_number(eps[nb].name) is None:
            return nb
        return None
    nb = cur_idx + step
    return nb if 0 <= nb < len(eps) else None


def chronological_episode_indices(episodes: tuple[PlayEpisode, ...], start_idx: int) -> list[int]:
    """Indices from ``start_idx`` onward in chronological (episode-number) order."""
    out: list[int] = []
    idx: int | None = start_idx if 0 <= start_idx < len(episodes) else None
    while idx is not None and idx not in out:
        out.append(idx)
        idx = adjacent_episode_index(episodes, idx, 1)
    return out


def detect_quality_badge(text: str) -> tuple[int, str]:
    """Classify stream quality rank & short display badge (4K > 蓝光 > 1080P > HD > 720P > TC)."""
    s = str(text or "").upper()
    if any(k in s for k in ("4K", "2160P", "UHD")):
        return 5, "4K"
    if any(k in s for k in ("蓝光", "REMUX", "BLURAY", "BD1080", "BD中字", "BD国语")):
        return 4, "蓝光"
    if any(k in s for k in ("1080P", "1080I", "FHD", "超清")):
        return 3, "1080P"
    if any(k in s for k in ("HD", "高清", "正片", "中字", "国语", "更新至", "全")):
        if any(k in s for k in ("TC", "TS", "抢先", "枪版", "CAM", "HDCAM")):
            return 0, "抢先版"
        return 2, "高清"
    if "720P" in s:
        return 1, "720P"
    if any(k in s for k in ("TC", "TS", "抢先", "枪版", "CAM")):
        return 0, "抢先版"
    return 1, ""


def clean_cinema_summary(text: str) -> str:
    """Strip common scrape/SEO tails from catalog synopses."""
    s = str(text or "").strip()
    if not s:
        return ""
    s = re.split(
        r"资源下载\s*[:：]|下载地址\s*[:：]|免费在线观看|网盘下载|夸克下载|百度网盘|阿里云盘|迅雷下载",
        s,
        maxsplit=1,
    )[0]
    return re.sub(r"\s+", " ", s).strip()[:500]


def parse_maccms_play_urls(
    vod_play_from: str,
    vod_play_url: str,
    *,
    source_id: str,
    source_name: str,
    remarks: str = "",
) -> tuple[PlayRoute, ...]:
    """Parse MacCMS v10 `vod_play_from` + `vod_play_url` into PlayRoute entries (direct streams only)."""
    raw_url = str(vod_play_url or "").strip()
    if not raw_url:
        return ()
    from_parts = [p.strip() for p in str(vod_play_from or "").split("$$$")]
    url_groups = raw_url.split("$$$")

    direct_routes: list[PlayRoute] = []
    for idx, group in enumerate(url_groups):
        group_str = group.strip()
        if not group_str:
            continue
        route_label = from_parts[idx] if idx < len(from_parts) and from_parts[idx] else f"线路 {idx + 1}"
        episodes: list[PlayEpisode] = []
        raw_eps = [seg.strip() for seg in group_str.split("#") if seg.strip()]
        for ep_i, seg in enumerate(raw_eps):
            if "$" in seg:
                ep_name, ep_url = seg.split("$", 1)
                ep_name = ep_name.strip() or f"第{ep_i + 1:02d}集"
                ep_url = ep_url.strip()
            else:
                ep_name = f"第{ep_i + 1:02d}集"
                ep_url = seg.strip()
            if is_direct_stream_url(ep_url):
                episodes.append(PlayEpisode(name=ep_name, url=ep_url, index=len(episodes)))
        if episodes:
            sample_hint = f"{remarks} {route_label} {episodes[0].name}"
            _qrank, qbadge = detect_quality_badge(sample_hint)
            direct_routes.append(
                PlayRoute(
                    name=f"{source_name} · {route_label}" if source_name else route_label,
                    source_id=source_id,
                    source_name=source_name,
                    episodes=tuple(episodes),
                    is_direct_stream=True,
                    quality=qbadge,
                )
            )

    def _route_score(rt: PlayRoute) -> tuple[int, int, int]:
        has_m3u8 = 1 if any(".m3u8" in ep.url.lower() for ep in rt.episodes[:3]) else 0
        q_rank, _ = detect_quality_badge(f"{rt.quality} {rt.name} {rt.episodes[0].name if rt.episodes else ''}")
        return (has_m3u8, q_rank, len(rt.episodes))

    direct_routes.sort(key=_route_score, reverse=True)
    return tuple(direct_routes)


def merge_cinema_items(items: list[CinemaItem]) -> list[CinemaItem]:
    """Merge cross-source items sharing the same normalized title+year while combining routes."""
    merged: dict[str, CinemaItem] = {}
    order: list[str] = []
    for it in items:
        key = it.key or make_item_key(it.title, it.year, it.vod_id or it.detail_url)
        if not key:
            continue
        existing = merged.get(key)
        if existing is None:
            merged[key] = replace(it, key=key)
            order.append(key)
            continue
        seen_urls = {ep.url for r in existing.routes for ep in r.episodes}
        extra_routes = [
            r for r in it.routes
            if any(ep.url not in seen_urls for ep in r.episodes)
        ]
        all_routes = existing.routes + tuple(extra_routes)
        dl_links = tuple(dict.fromkeys((*existing.download_links, *it.download_links)))
        merged[key] = replace(
            existing,
            poster_url=existing.poster_url or it.poster_url,
            year=existing.year or it.year,
            area=existing.area or it.area,
            category=existing.category or it.category,
            remarks=existing.remarks or it.remarks,
            actor=existing.actor or it.actor,
            director=existing.director or it.director,
            summary=existing.summary if len(existing.summary) >= len(it.summary) else it.summary,
            detail_url=existing.detail_url or it.detail_url,
            routes=all_routes,
            download_links=dl_links,
        )
    return [merged[k] for k in order]
