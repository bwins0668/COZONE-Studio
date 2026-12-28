"""Persistent storage, schema migration & pack import/export for selectable Cinema sites & VOD resolvers."""
from __future__ import annotations

from dataclasses import dataclass, replace
import ipaddress
import json
import os
from pathlib import Path
import re
import tempfile
import time
from typing import Iterable
from urllib.parse import urlsplit

from . import cinema_models as _cinema_models
from . import durable
from .cinema_models import CinemaCategory, CinemaItem, CinemaSource
from .settings import app_dir

CINEMA_SOURCE_KINDS: tuple[str, ...] = (
    *(k for k in _cinema_models.CINEMA_SOURCE_KINDS if k != "maccms_xml"),
    "maccms_xml",
)
CINEMA_SOURCE_KIND_LABELS: dict[str, str] = _cinema_models.CINEMA_SOURCE_KIND_LABELS
CINEMA_SOURCE_KIND_LABELS.setdefault("maccms_xml", "标准XML播源（免登直播）")
_cinema_models.CINEMA_SOURCE_KINDS = CINEMA_SOURCE_KINDS

CINEMA_STORE_FILENAME = "cinema_sources.json"
CINEMA_STORE_SCHEMA = 8
CINEMA_BUILTIN_CATALOG_REV = 2
CINEMA_PACK_SCHEMA = "cozone.cinema-source-pack.v1"
MAX_CINEMA_SOURCES = 128
MAX_CINEMA_PACK_BYTES = 512 * 1024
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")

LATENCY_STATE_UNTESTED = "untested"
LATENCY_STATE_MEASURED = "measured"
LATENCY_STATE_CACHED = "cached"
LATENCY_STATE_UNAVAILABLE = "unavailable"
LATENCY_STATES: tuple[str, ...] = (
    LATENCY_STATE_UNTESTED,
    LATENCY_STATE_MEASURED,
    LATENCY_STATE_CACHED,
    LATENCY_STATE_UNAVAILABLE,
)
_CACHED_HEALTH_MAX_AGE_SEC = 172_800.0


@dataclass(frozen=True)
class SourceLatencyRecord:
    """Explicit 4-state latency record separating local real probes from cached history."""

    state: str = LATENCY_STATE_UNTESTED
    latency_ms: int | None = None
    detail: str = ""
    measured_at: float = 0.0


def classify_source_latency(
    *,
    probe_result: tuple[bool, int, str] | None = None,
    cached_latency_ms: int | None = None,
    measured_at: float = 0.0,
) -> SourceLatencyRecord:
    """Classify a cinema source into one of 4 explicit states: measured / unavailable / cached / untested."""
    if probe_result is not None:
        ok, raw_ms, detail_raw = probe_result
        detail = str(detail_raw or "").strip()
        try:
            ms_val = int(round(float(raw_ms)))
        except (TypeError, ValueError):
            ms_val = 0
        if ok:
            return SourceLatencyRecord(
                state=LATENCY_STATE_MEASURED,
                latency_ms=max(0, ms_val),
                detail=detail,
                measured_at=float(measured_at or time.time()),
            )
        return SourceLatencyRecord(
            state=LATENCY_STATE_UNAVAILABLE,
            latency_ms=ms_val if ms_val > 0 else None,
            detail=detail,
            measured_at=float(measured_at or time.time()),
        )
    if cached_latency_ms is not None:
        try:
            cached_val = int(round(float(cached_latency_ms)))
        except (TypeError, ValueError):
            cached_val = 0
        if cached_val > 0:
            return SourceLatencyRecord(
                state=LATENCY_STATE_CACHED,
                latency_ms=cached_val,
                detail="",
                measured_at=0.0,
            )
    return SourceLatencyRecord(state=LATENCY_STATE_UNTESTED)


def format_source_latency(record: SourceLatencyRecord | None) -> str:
    """Render one of the 4 explicit latency labels for UI tables and diagnostics."""
    rec = record if record is not None else SourceLatencyRecord(state=LATENCY_STATE_UNTESTED)
    if rec.state == LATENCY_STATE_MEASURED:
        return f"本机实测 {max(0, int(rec.latency_ms or 0))} ms"
    if rec.state == LATENCY_STATE_CACHED:
        return f"缓存 {max(0, int(rec.latency_ms or 0))} ms (待复测)"
    if rec.state == LATENCY_STATE_UNAVAILABLE:
        return "不可用/超时"
    return "未实测"


def summarize_source_latencies(
    sources: Iterable[CinemaSource],
    records: dict[str, SourceLatencyRecord],
) -> dict[str, int]:
    """Return exact counts partitioning sources across the 4 latency states."""
    src_list = list(sources)
    counts = {
        "total": len(src_list),
        "enabled": 0,
        "disabled": 0,
        "measured": 0,
        "cached": 0,
        "unavailable": 0,
        "untested": 0,
    }
    for src in src_list:
        if src.enabled:
            counts["enabled"] += 1
        else:
            counts["disabled"] += 1
        rec = records.get(src.id)
        st = rec.state if rec is not None else LATENCY_STATE_UNTESTED
        if st in (LATENCY_STATE_MEASURED, LATENCY_STATE_CACHED, LATENCY_STATE_UNAVAILABLE, LATENCY_STATE_UNTESTED):
            counts[st] += 1
        else:
            counts[LATENCY_STATE_UNTESTED] += 1
    return counts


def is_health_entry_demoted(entry: dict) -> bool:
    """Return True if a persisted cinema_health.json record reflects an unrecovered malformed/circuit-broken source."""
    if not isinstance(entry, dict):
        return False
    try:
        malformed_fail = float(entry.get("malformed_fail") or 0.0)
        consec_fail = float(entry.get("consec_fail") or 0.0)
    except (TypeError, ValueError):
        return False
    return malformed_fail > 0.0 or consec_fail >= 3.0


def load_cached_source_latencies(base_dir: Path | None = None) -> dict[str, int]:
    """Read historical EWMA latencies from cinema_health.json without treating them as fresh local probes."""
    bd = Path(base_dir) if base_dir is not None else app_dir()
    fp = bd / "cinema_health.json"
    if not fp.is_file():
        return {}
    try:
        data = json.loads(fp.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    now_wall = time.time()
    out: dict[str, int] = {}
    for sid, entry in data.items():
        if not isinstance(entry, dict) or is_health_entry_demoted(entry):
            continue
        try:
            updated_at = float(entry.get("updated_at") or 0.0)
            ok_cnt = float(entry.get("ok_cnt") or 0.0)
            ewma_ms = float(entry.get("ewma_ms") or 0.0)
        except (TypeError, ValueError):
            continue
        if ok_cnt <= 0.0 or ewma_ms <= 0.0:
            continue
        if updated_at > 0.0 and (now_wall - updated_at) > _CACHED_HEALTH_MAX_AGE_SEC:
            continue
        out[str(sid)] = int(round(max(1.0, min(15_000.0, ewma_ms))))
    return out


def _atomic_write_validated_json(
    dest: Path,
    payload_text: str,
    *,
    expected_schema: object | None = None,
    expected_source_count: int | None = None,
) -> Path:
    """Write UTF-8 JSON to an owned same-dir temp file, validate on disk, then atomically os.replace."""
    encoded = str(payload_text).encode("utf-8")
    if not encoded:
        raise ValueError("JSON 导出内容为空")
    pre_doc = json.loads(encoded.decode("utf-8"))
    if not isinstance(pre_doc, dict):
        raise ValueError("JSON 导出根节点无效")
    if expected_schema is not None and pre_doc.get("schema") != expected_schema:
        raise ValueError("JSON 导出 schema 校验失败")
    if expected_source_count is not None:
        pre_sources = pre_doc.get("sources")
        if not isinstance(pre_sources, list) or len(pre_sources) != expected_source_count:
            raise ValueError("JSON 导出片源数量校验失败")

    target = Path(dest)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    fd_owned = True
    try:
        with os.fdopen(fd, "wb") as fh:
            fd_owned = False
            fh.write(encoded)
            fh.flush()
            os.fsync(fh.fileno())
        if tmp_path.stat().st_size != len(encoded):
            raise OSError("临时文件写入长度不匹配")
        verified = json.loads(tmp_path.read_text(encoding="utf-8"))
        if not isinstance(verified, dict):
            raise OSError("临时文件 JSON 结构校验失败")
        if expected_schema is not None and verified.get("schema") != expected_schema:
            raise OSError("临时文件 schema 校验失败")
        if expected_source_count is not None:
            v_sources = verified.get("sources")
            if not isinstance(v_sources, list) or len(v_sources) != expected_source_count:
                raise OSError("临时文件片源数量校验失败")
        durable._replace(tmp_path, target, retries=durable.GUI_RETRIES, max_wait=durable.GUI_MAX_WAIT)
        return target
    except BaseException:
        if fd_owned:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise

FORBIDDEN_CINEMA_DOMAIN_TOKENS: tuple[str, ...] = (
    "instagram.com",
    "lclf",
    "cg51",
    "51cg",
    "cgw",
    "hjsq",
    "haijiao",
    "qysq",
)

# Cross-platform MacCMS source hygiene synced from cozone-web live audits:
# Built-in entries stay enabled in default_cinema_sources() (preserving the 54 total / 52 active contract),
# while runtime health ranking & Wave-1 scheduling demote known dead/poisoned sources until a local probe proves recovery.
DEMOTED_MACCMS_SOURCE_IDS: frozenset[str] = frozenset(
    {
        "vod_maoyan",
        "vod_wujin",
        "vod_shandian",
        "vod_okzy",
        "vod_ruyi",
    }
)

DEAD_STREAM_HOST_SUFFIXES: tuple[str, ...] = (
    "maoyanplay.top",
    "ppqrrs.com",
    "qqqrst.com",
    "yaaabc.com",
    "ryiplay18.com",
)

SHARED_CDN_GROUPS: dict[str, str] = {
    "vod_hongniu": "bfvvs",
    "vod_hongniu_bak": "bfvvs",
    "vod_hongniu_cdn": "bfvvs",
    "vod_jyzy": "kuktxu",
    "vod_jinying_bak": "kuktxu",
    "vod_jyzy_cdn": "kuktxu",
    "vod_jinying_cdn": "kuktxu",
    "vod_modu": "modu",
    "vod_modu_bak": "modu",
    "vod_xinlang": "xluuss",
    "vod_subo": "xluuss",
    "vod_subo_cdn": "xluuss",
}


def is_source_hygiene_demoted(source_id: str) -> bool:
    """Return True if *source_id* is flagged in the cross-platform dead/poisoned MacCMS hygiene demotion set."""
    return str(source_id or "").strip() in DEMOTED_MACCMS_SOURCE_IDS


def is_dead_stream_url(url: str) -> bool:
    """Return True if *url* points to a known dead/poisoned MacCMS stream CDN host."""
    raw = str(url or "").strip()
    if not raw:
        return False
    try:
        host = (urlsplit(raw).hostname or "").strip().lower().rstrip(".")
    except ValueError:
        return False
    if not host:
        return False
    return any(host == suffix or host.endswith(f".{suffix}") for suffix in DEAD_STREAM_HOST_SUFFIXES)

# 8 expanded Cinema discovery verticals (5 new verticals beyond Movies & TV)
CINEMA_VERTICALS: tuple[tuple[str, str], ...] = (
    ("curated", "精选热榜"),
    ("movie", "电影"),
    ("tv", "剧集"),
    ("anime", "动漫·新番周历"),
    ("documentary", "纪录片·人文"),
    ("variety", "综艺·演唱会"),
    ("sports", "体育·赛事"),
    ("short_drama", "短剧专区"),
)

VERTICAL_CATEGORY_KEYWORDS: dict[str, tuple[str, ...]] = {
    "movie": ("电影", "动作片", "科幻片", "喜剧片", "剧情片", "movie"),
    "tv": ("电视剧", "连续剧", "剧集", "国产剧", "欧美剧", "日韩剧", "港台剧", "tv"),
    "anime": ("动漫", "动画", "番剧", "日漫", "国漫", "anime"),
    "documentary": ("纪录片", "记录片", "人文", "探索", "历史", "自然", "documentary"),
    "variety": ("综艺", "演唱会", "晚会", "真人秀", "脱口秀", "variety"),
    "sports": ("体育", "赛事", "足球", "篮球", "NBA", "英超", "欧冠", "F1", "sports"),
    "short_drama": ("短剧", "爽剧", "微短剧", "反转爽剧", "女频", "男频", "短剧大全"),
}

SHORT_DRAMA_KEYWORDS: tuple[str, ...] = (
    "短剧",
    "爽剧",
    "微短剧",
    "反转爽剧",
    "女频恋爱",
    "男频爽剧",
    "短剧大全",
    "抖音短剧",
    "快手短剧",
    "有声动漫短剧",
    "霸总短剧",
    "古装短剧",
    "都市短剧",
)


def is_short_drama_item(item: CinemaItem) -> bool:
    """Return True if a CinemaItem belongs to short-drama / 爽剧 / 微短剧 feeds."""
    cat = str(getattr(item, "category", "") or "").strip()
    title = str(getattr(item, "title", "") or "").strip()
    remarks = str(getattr(item, "remarks", "") or "").strip()
    if any(k in cat for k in ("短剧", "爽剧", "微短剧", "女频", "男频")):
        return True
    combined = f"{title} {remarks}"
    return any(k in combined for k in SHORT_DRAMA_KEYWORDS)


def filter_items_for_vertical(items: Iterable[CinemaItem], vertical_id: str) -> list[CinemaItem]:
    """Automatically isolate 短剧/爽剧/微短剧 OUT of 电影/剧集/精选热榜 unless 短剧专区 is explicitly selected."""
    vid = str(vertical_id or "curated").strip().lower()
    seq = list(items)
    if vid == "short_drama":
        short_only = [it for it in seq if is_short_drama_item(it)]
        return short_only if short_only else seq
    return [it for it in seq if not is_short_drama_item(it)]


def match_vertical_provider_category(vertical_id: str, categories: Iterable[CinemaCategory]) -> str:
    """Resolve the best matching upstream provider category ID for a Cinema vertical, or '' if none."""
    vid = str(vertical_id or "").strip().lower()
    kws = VERTICAL_CATEGORY_KEYWORDS.get(vid)
    if not kws:
        return ""
    cats = list(categories)
    for kw in kws:
        kl = kw.lower()
        for c in cats:
            if kl in str(c.name or "").lower():
                return c.id
    return ""


def default_cinema_sources() -> tuple[CinemaSource, ...]:
    """Default selectable catalog sites (rrdynb.com primary + hot aggregator) & verified login-free VOD pool.

    Ordered by measured live TTFB latency, 3-hop HLS segment playability, and zero-login search reliability.
    """
    return (
        CinemaSource(
            id="rrdynb_catalog",
            name="人人电影网（精选片单）",
            kind="rrdynb_catalog",
            endpoint="https://www.rrdynb.com",
            enabled=True,
            needs_proxy=False,
            note="主选影视目录站（电影 / 电视剧 / 动漫 / 经典老片）；自动联动高清源并过滤无播源条目",
            is_builtin=True,
            role="catalog",
        ),
        CinemaSource(
            id="hot_aggregator",
            name="全网热播",
            kind="hot_aggregator",
            endpoint="https://api.ukuapi.com/api.php/provide/vod/at/json/",
            enabled=True,
            needs_proxy=False,
            note="聚合前排低延迟高清免登录影库（电影 / 剧集 / 动漫 / 综艺），首屏直出可播片单",
            is_builtin=True,
            role="catalog",
        ),
        # --- Tier-1: Search + Browse + 3-Hop HLS Verified HTTPS MacCMS v10 VODs (ordered by TTFB) ---
        CinemaSource(
            id="vod_guangsu",
            name="光速线路",
            kind="maccms_json",
            endpoint="https://api.guangsuapi.com/api.php/provide/vod/at/json",
            enabled=True,
            needs_proxy=False,
            note="HTTPS 低延迟直连 HLS 片源（电影 / 剧集 / 动漫 / 综艺）",
            is_builtin=True,
            role="both",
        ),
        CinemaSource(
            id="vod_dytt",
            name="电影天堂",
            kind="maccms_json",
            endpoint="https://caiji.dyttzyapi.com/api.php/provide/vod/",
            enabled=True,
            needs_proxy=False,
            note="HTTPS 电影、剧集与综艺主干片源",
            is_builtin=True,
            role="both",
        ),
        CinemaSource(
            id="vod_maoyan",
            name="猫眼线路",
            kind="maccms_json",
            endpoint="https://api.maoyanapi.top/api.php/provide/vod/",
            enabled=True,
            needs_proxy=False,
            note="HTTPS 综合电影与热播剧集片源",
            is_builtin=True,
            role="both",
        ),
        CinemaSource(
            id="vod_ikun",
            name="iKun 线路",
            kind="maccms_json",
            endpoint="https://ikunzyapi.com/api.php/provide/vod/",
            enabled=True,
            needs_proxy=False,
            note="HTTPS 热播剧、综艺与动漫片源",
            is_builtin=True,
            role="both",
        ),
        CinemaSource(
            id="vod_xinlang",
            name="新浪线路",
            kind="maccms_json",
            endpoint="https://api.xinlangapi.com/xinlangapi.php/provide/vod/",
            enabled=True,
            needs_proxy=False,
            note="HTTPS 综合影视与纪录片源",
            is_builtin=True,
            role="both",
        ),
        CinemaSource(
            id="vod_zuid",
            name="最大线路",
            kind="maccms_json",
            endpoint="https://api.zuidapi.com/api.php/provide/vod/",
            enabled=True,
            needs_proxy=False,
            note="HTTPS 综合片库与体育赛事片源",
            is_builtin=True,
            role="both",
        ),
        CinemaSource(
            id="vod_jyzy",
            name="金鹰线路",
            kind="maccms_json",
            endpoint="https://jyzyapi.com/api.php/provide/vod/",
            enabled=True,
            needs_proxy=False,
            note="HTTPS 直连 HLS 电影与剧集片源",
            is_builtin=True,
            role="both",
        ),
        CinemaSource(
            id="vod_huohu",
            name="火狐线路",
            kind="maccms_json",
            endpoint="https://hhzyapi.com/api.php/provide/vod/",
            enabled=True,
            needs_proxy=False,
            note="HTTPS 新片、热播剧集与动漫片源",
            is_builtin=True,
            role="both",
        ),
        CinemaSource(
            id="vod_hongniu",
            name="红牛线路",
            kind="maccms_json",
            endpoint="https://www.hongniuzy2.com/api.php/provide/vod/",
            enabled=True,
            needs_proxy=False,
            note="HTTPS 免登录 MacCMS v10 HLS 片源",
            is_builtin=True,
            role="both",
        ),
        CinemaSource(
            id="vod_uku",
            name="U酷线路",
            kind="maccms_json",
            endpoint="https://api.ukuapi88.com/api.php/provide/vod/",
            enabled=True,
            needs_proxy=False,
            note="HTTPS 综合电影、剧集与综艺片库",
            is_builtin=True,
            role="both",
        ),
        CinemaSource(
            id="vod_subo",
            name="速播线路",
            kind="maccms_json",
            endpoint="https://www.subozy.com/api.php/provide/vod/",
            enabled=True,
            needs_proxy=False,
            note="HTTPS 电影、剧集与纪录片源",
            is_builtin=True,
            role="both",
        ),
        CinemaSource(
            id="vod_ffzy",
            name="非凡线路",
            kind="maccms_json",
            endpoint="https://cj.ffzyapi.com/api.php/provide/vod/",
            enabled=True,
            needs_proxy=False,
            note="HTTPS 剧集、电影与动漫主干片源",
            is_builtin=True,
            role="both",
        ),
        CinemaSource(
            id="vod_360",
            name="360线路",
            kind="maccms_json",
            endpoint="https://360zy5.com/api.php/provide/vod/",
            enabled=True,
            needs_proxy=False,
            note="HTTPS 综合影视与短剧片源",
            is_builtin=True,
            role="both",
        ),
        CinemaSource(
            id="vod_hongniu_bak",
            name="红牛二线",
            kind="maccms_json",
            endpoint="https://www.hongniuzy3.com/api.php/provide/vod/",
            enabled=True,
            needs_proxy=False,
            note="HTTPS 独立域名容灾线路",
            is_builtin=True,
            role="both",
        ),
        CinemaSource(
            id="vod_jinying_bak",
            name="金鹰二线",
            kind="maccms_json",
            endpoint="https://jinyingzy.com/api.php/provide/vod/",
            enabled=True,
            needs_proxy=False,
            note="HTTPS 独立域名容灾线路",
            is_builtin=True,
            role="both",
        ),
        CinemaSource(
            id="vod_modu",
            name="魔都线路",
            kind="maccms_json",
            endpoint="https://www.mdzyapi.com/api.php/provide/vod/",
            enabled=True,
            needs_proxy=False,
            note="HTTPS 新番动漫与剧集片源",
            is_builtin=True,
            role="both",
        ),
        CinemaSource(
            id="vod_modu_bak",
            name="魔都二线",
            kind="maccms_json",
            endpoint="https://caiji.moduapi.cc/api.php/provide/vod/",
            enabled=True,
            needs_proxy=False,
            note="HTTPS 动漫与剧集独立容灾线路",
            is_builtin=True,
            role="both",
        ),
        CinemaSource(
            id="vod_huya",
            name="虎牙线路",
            kind="maccms_json",
            endpoint="https://www.huyaapi.com/api.php/provide/vod/at/json",
            enabled=True,
            needs_proxy=False,
            note="HTTPS 综艺、纪录片与剧集片源",
            is_builtin=True,
            role="both",
        ),
        CinemaSource(
            id="vod_iqiyi",
            name="奇艺线路",
            kind="maccms_json",
            endpoint="https://iqiyizyapi.com/api.php/provide/vod/",
            enabled=True,
            needs_proxy=False,
            note="HTTPS 动漫、剧集与港台综艺片源",
            is_builtin=True,
            role="both",
        ),
        CinemaSource(
            id="vod_ruyi",
            name="如意线路",
            kind="maccms_json",
            endpoint="https://cj.rycjapi.com/api.php/provide/vod/",
            enabled=True,
            needs_proxy=False,
            note="HTTPS 电影、国产剧与大陆综艺片源",
            is_builtin=True,
            role="both",
        ),
        # --- Tier-2: Browse + 3-Hop HLS Verified HTTPS MacCMS v10 VODs (ordered by TTFB) ---
        CinemaSource(
            id="vod_wujin",
            name="无尽线路",
            kind="maccms_json",
            endpoint="https://api.wujinapi.me/api.php/provide/vod/",
            enabled=True,
            needs_proxy=False,
            note="HTTPS 经典老片与海外剧集片库",
            is_builtin=True,
            role="both",
        ),
        CinemaSource(
            id="vod_suoni",
            name="索尼线路",
            kind="maccms_json",
            endpoint="https://suoniapi.com/api.php/provide/vod/",
            enabled=True,
            needs_proxy=False,
            note="HTTPS 电影、欧美剧与综艺片库",
            is_builtin=True,
            role="both",
        ),
        CinemaSource(
            id="vod_yinghua",
            name="樱花线路",
            kind="maccms_json",
            endpoint="https://api.apiyhzy.com/api.php/provide/vod/",
            enabled=True,
            needs_proxy=False,
            note="HTTPS 动漫、电影与连续剧片库",
            is_builtin=True,
            role="both",
        ),
        CinemaSource(
            id="vod_kuaiche",
            name="快车线路",
            kind="maccms_json",
            endpoint="https://caiji.kuaichezy.org/api.php/provide/vod/",
            enabled=True,
            needs_proxy=False,
            note="HTTPS 日韩剧、电影与体育赛事片库",
            is_builtin=True,
            role="both",
        ),
        CinemaSource(
            id="vod_shandian",
            name="闪电线路",
            kind="maccms_json",
            endpoint="https://sdzyapi.com/api.php/provide/vod/",
            enabled=True,
            needs_proxy=False,
            note="HTTPS 欧美剧、综艺与电影片库",
            is_builtin=True,
            role="both",
        ),
        CinemaSource(
            id="vod_niuniu",
            name="牛牛线路",
            kind="maccms_json",
            endpoint="https://api.niuniuzy.me/api.php/provide/vod/",
            enabled=True,
            needs_proxy=False,
            note="HTTPS 综合剧集、综艺与赛事片库",
            is_builtin=True,
            role="both",
        ),
        CinemaSource(
            id="vod_yaya",
            name="鸭鸭线路",
            kind="maccms_json",
            endpoint="https://cj.yayazy.net/api.php/provide/vod/",
            enabled=True,
            needs_proxy=False,
            note="HTTPS 日韩剧、动漫与电影片库",
            is_builtin=True,
            role="both",
        ),
        CinemaSource(
            id="vod_okzy",
            name="OK线路",
            kind="maccms_json",
            endpoint="https://okzyw.cc/api.php/provide/vod/",
            enabled=True,
            needs_proxy=False,
            note="HTTPS 综合电影、连续剧与动漫片库",
            is_builtin=True,
            role="both",
        ),
        # --- Demoted / Optional Disabled Entries ---
        CinemaSource(
            id="vod_jszy",
            name="极速线路（备用）",
            kind="maccms_json",
            endpoint="https://jszyapi.com/api.php/provide/vod/",
            enabled=False,
            needs_proxy=False,
            note="备用线路（上游流媒体节点维护中，默认关闭以免拖慢解析）",
            is_builtin=True,
            role="both",
        ),
        CinemaSource(
            id="archive_public_cinema",
            name="Internet Archive 公共领域经典（可选站）",
            kind="archive_open",
            endpoint="https://archive.org/advancedsearch.php",
            enabled=False,
            needs_proxy=False,
            note="可选开源公版影库（经典黑白片/纪录片/动画，默认关闭以免干扰中文影视搜索）",
            is_builtin=True,
            role="catalog",
        ),
        # --- v1.1.0 Verified Live HTTP 200 Expansion Pool (Unique HTTPS Hosts + MacCMS v10 JSON & XML) ---
        CinemaSource(
            id="vod_jyzy_cdn",
            name="金鹰高速线",
            kind="maccms_json",
            endpoint="https://www.jyzyapi.com/api.php/provide/vod/",
            enabled=True,
            needs_proxy=False,
            note="HTTPS 实测低延迟直连 HLS 电影与热播剧集片源",
            is_builtin=True,
            role="both",
        ),
        CinemaSource(
            id="vod_jisu_cdn",
            name="吉速高清线",
            kind="maccms_json",
            endpoint="https://www.jszyapi.com/api.php/provide/vod/",
            enabled=True,
            needs_proxy=False,
            note="HTTPS 实测低延迟综合电影、剧集与动漫片源",
            is_builtin=True,
            role="both",
        ),
        CinemaSource(
            id="vod_suoni_cdn",
            name="索尼海外线",
            kind="maccms_json",
            endpoint="https://www.suoniapi.com/api.php/provide/vod/",
            enabled=True,
            needs_proxy=False,
            note="HTTPS 实测低延迟电影、欧美剧与综艺片源",
            is_builtin=True,
            role="both",
        ),
        CinemaSource(
            id="vod_huohu_zy",
            name="火狐二线",
            kind="maccms_json",
            endpoint="https://huohuzy.com/api.php/provide/vod/",
            enabled=True,
            needs_proxy=False,
            note="HTTPS 独立域名新片、连续剧与动漫片源",
            is_builtin=True,
            role="both",
        ),
        CinemaSource(
            id="vod_sdzy_cdn",
            name="闪电海外线",
            kind="maccms_json",
            endpoint="https://www.sdzyapi.com/api.php/provide/vod/",
            enabled=True,
            needs_proxy=False,
            note="HTTPS 欧美剧、热播综艺与电影片源",
            is_builtin=True,
            role="both",
        ),
        CinemaSource(
            id="vod_okzy_cdn",
            name="OK海外线",
            kind="maccms_json",
            endpoint="https://www.okzyw.cc/api.php/provide/vod/",
            enabled=True,
            needs_proxy=False,
            note="HTTPS 综合电影、连续剧与动漫海外容灾线",
            is_builtin=True,
            role="both",
        ),
        CinemaSource(
            id="vod_ikun_cdn",
            name="iKun海外线",
            kind="maccms_json",
            endpoint="https://www.ikunzyapi.com/api.php/provide/vod/",
            enabled=True,
            needs_proxy=False,
            note="HTTPS 热播剧集、综艺与新番动漫容灾线",
            is_builtin=True,
            role="both",
        ),
        CinemaSource(
            id="vod_jinying_cdn",
            name="金鹰三线",
            kind="maccms_json",
            endpoint="https://www.jinyingzy.com/api.php/provide/vod/",
            enabled=True,
            needs_proxy=False,
            note="HTTPS 独立主机电影与连续剧高速片库",
            is_builtin=True,
            role="both",
        ),
        CinemaSource(
            id="vod_lzi_xml",
            name="量子XML快线",
            kind="maccms_xml",
            endpoint="https://cj.lziapi.com/api.php/provide/vod/at/xml/",
            enabled=True,
            needs_proxy=False,
            note="HTTPS MacCMS v10 标准 XML 直连 HLS 高清全量片库",
            is_builtin=True,
            role="both",
        ),
        CinemaSource(
            id="vod_ikun_xml",
            name="iKun XML快线",
            kind="maccms_xml",
            endpoint="https://www.ikunzy.org/api.php/provide/vod/at/xml/",
            enabled=True,
            needs_proxy=False,
            note="HTTPS MacCMS v10 标准 XML 综艺、剧集与新番动漫专线",
            is_builtin=True,
            role="both",
        ),
        CinemaSource(
            id="vod_hongniu_cdn",
            name="红牛海外线",
            kind="maccms_json",
            endpoint="https://hongniuzy2.com/api.php/provide/vod/",
            enabled=True,
            needs_proxy=False,
            note="HTTPS 红牛独立主机电影与剧集 HLS 片源",
            is_builtin=True,
            role="both",
        ),
        CinemaSource(
            id="vod_wujin_com",
            name="无尽主干线",
            kind="maccms_json",
            endpoint="https://api.wujinapi.com/api.php/provide/vod/",
            enabled=True,
            needs_proxy=False,
            note="HTTPS 经典老片、海外剧集与纪录片主干库",
            is_builtin=True,
            role="both",
        ),
        CinemaSource(
            id="vod_wujin_cc",
            name="无尽海外线",
            kind="maccms_json",
            endpoint="https://api.wujinapi.cc/api.php/provide/vod/",
            enabled=True,
            needs_proxy=False,
            note="HTTPS 无尽海外 CDN 容灾线路",
            is_builtin=True,
            role="both",
        ),
        CinemaSource(
            id="vod_baofeng",
            name="暴风线路",
            kind="maccms_json",
            endpoint="https://bfzyapi.com/api.php/provide/vod/",
            enabled=True,
            needs_proxy=False,
            note="HTTPS 综合电影、热播剧集、动漫与短剧海量片库",
            is_builtin=True,
            role="both",
        ),
        CinemaSource(
            id="vod_baofeng_xml",
            name="暴风XML快线",
            kind="maccms_xml",
            endpoint="https://by.bfzyapi.com/api.php/provide/vod/at/xml/",
            enabled=True,
            needs_proxy=False,
            note="HTTPS MacCMS v10 标准 XML 独立节点容灾快线",
            is_builtin=True,
            role="both",
        ),
        CinemaSource(
            id="vod_subo_cdn",
            name="速播采集线",
            kind="maccms_json",
            endpoint="https://subocaiji.com/api.php/provide/vod/",
            enabled=True,
            needs_proxy=False,
            note="HTTPS 电影、国产剧与纪录片独立主机线路",
            is_builtin=True,
            role="both",
        ),
        CinemaSource(
            id="vod_tyyszy",
            name="天涯影视线",
            kind="maccms_json",
            endpoint="https://tyyszy.com/api.php/provide/vod/",
            enabled=True,
            needs_proxy=False,
            note="HTTPS 院线新片、连续剧与爽剧短剧综合片库",
            is_builtin=True,
            role="both",
        ),
        CinemaSource(
            id="vod_ffzy_xml",
            name="非凡XML快线",
            kind="maccms_xml",
            endpoint="https://api.ffzyapi.com/api.php/provide/vod/at/xml/",
            enabled=True,
            needs_proxy=False,
            note="HTTPS MacCMS v10 标准 XML 剧集与新番动漫专线",
            is_builtin=True,
            role="both",
        ),
        CinemaSource(
            id="vod_yhzy",
            name="樱花动漫专线",
            kind="maccms_json",
            endpoint="https://m3u8.apiyhzy.com/api.php/provide/vod/",
            enabled=True,
            needs_proxy=False,
            note="HTTPS 新番动漫、国漫与剧场版直连 m3u8 专线",
            is_builtin=True,
            role="both",
        ),
        CinemaSource(
            id="vod_bdzy",
            name="百度云影视线",
            kind="maccms_json",
            endpoint="https://api.apibdzy.com/api.php/provide/vod/",
            enabled=True,
            needs_proxy=False,
            note="HTTPS 经典电影、国产剧与港台剧集直连片源",
            is_builtin=True,
            role="both",
        ),
        CinemaSource(
            id="vod_1080zyku",
            name="1080高清库",
            kind="maccms_json",
            endpoint="https://api.1080zyku.com/inc/apijson.php",
            enabled=True,
            needs_proxy=False,
            note="HTTPS 1080P 高码率电影、剧集与综艺片库",
            is_builtin=True,
            role="both",
        ),
        CinemaSource(
            id="vod_360zy",
            name="360影视二线",
            kind="maccms_json",
            endpoint="https://360zy.com/api.php/provide/vod/",
            enabled=True,
            needs_proxy=False,
            note="HTTPS 综合电影、电视剧与微短剧独立容灾线",
            is_builtin=True,
            role="both",
        ),
    )


def validate_cinema_endpoint(endpoint: str, *, allow_private: bool = False) -> tuple[bool, str]:
    """Validate endpoint URL scheme, enforce compliance blocklist, and block SSRF targets."""
    raw = str(endpoint or "").strip()
    if not raw:
        return False, "接口地址不能为空"
    sp = urlsplit(raw)
    if sp.scheme.lower() not in ("http", "https"):
        return False, "仅支持 http:// 或 https:// 地址"
    if sp.username or sp.password:
        return False, "禁止在片源地址中携带账号或凭据"
    host = (sp.hostname or "").strip().lower()
    if not host:
        return False, "缺少有效主机名"
    low_full = f"{host}{(sp.path or '').lower()}"
    if any(tok in low_full for tok in FORBIDDEN_CINEMA_DOMAIN_TOKENS):
        return False, "该站点不在合规影院片源范围内"
    if not allow_private:
        if host in ("localhost", "localhost.localdomain") or host.endswith(".local"):
            return False, "默认禁止指向本机或内网域名"
        try:
            ip = ipaddress.ip_address(host)
            mapped = getattr(ip, "ipv4_mapped", None)
            for cand_ip in ((ip, mapped) if mapped is not None else (ip,)):
                if (
                    cand_ip.is_private
                    or cand_ip.is_loopback
                    or cand_ip.is_link_local
                    or cand_ip.is_reserved
                    or cand_ip.is_multicast
                    or cand_ip.is_unspecified
                ):
                    return False, "默认禁止指向内网或回环 IP"
        except ValueError:
            pass
    return True, ""


def _serialize_source(src: CinemaSource) -> dict:
    return {
        "id": src.id,
        "name": src.name,
        "kind": src.kind,
        "endpoint": src.endpoint,
        "enabled": bool(src.enabled),
        "needs_proxy": bool(src.needs_proxy),
        "note": src.note,
        "headers": [[k, v] for k, v in src.headers],
        "is_builtin": bool(src.is_builtin),
        "role": src.role,
    }


def _deserialize_source(raw: dict) -> CinemaSource | None:
    if not isinstance(raw, dict):
        return None
    kind = str(raw.get("kind") or "maccms_json").strip()
    if kind not in CINEMA_SOURCE_KINDS:
        kind = "maccms_json"
    sid = str(raw.get("id") or "").strip()
    name = str(raw.get("name") or sid or "未命名片源").strip()
    endpoint = str(raw.get("endpoint") or raw.get("api") or "").strip()
    if not endpoint:
        return None
    if not sid or not _ID_RE.match(sid):
        slug = re.sub(r"[^A-Za-z0-9_.-]+", "_", name).strip("_")[:32] or "vod"
        sid = f"src_{slug}_{abs(hash(endpoint)) % 100000}"
    hdrs: list[tuple[str, str]] = []
    raw_hdrs = raw.get("headers")
    if isinstance(raw_hdrs, dict):
        for k, v in raw_hdrs.items():
            ks, vs = str(k).strip(), str(v).strip()
            if ks and vs:
                hdrs.append((ks, vs))
    elif isinstance(raw_hdrs, list):
        for pair in raw_hdrs:
            if isinstance(pair, (list, tuple)) and len(pair) == 2:
                ks, vs = str(pair[0]).strip(), str(pair[1]).strip()
                if ks and vs:
                    hdrs.append((ks, vs))
    role = str(raw.get("role") or ("catalog" if kind in ("rrdynb_catalog", "archive_open") else "both")).strip()
    if role not in ("catalog", "resolver", "both"):
        role = "both"
    return CinemaSource(
        id=sid,
        name=name[:80],
        kind=kind,
        endpoint=endpoint,
        enabled=bool(raw.get("enabled", True)),
        needs_proxy=bool(raw.get("needs_proxy", False)),
        note=str(raw.get("note") or "")[:240],
        headers=tuple(hdrs),
        is_builtin=bool(raw.get("is_builtin", False)),
        role=role,
    )


def parse_imported_vod_json(raw_text: str) -> tuple[list[CinemaSource], list[str]]:
    """Parse COZONE cinema packs OR LibreTV/MoonTV/TVBox-style VOD JSON configs."""
    text = str(raw_text or "").lstrip("\ufeff \t\r\n").strip()
    if not text:
        return [], ["导入内容为空"]
    if len(text.encode("utf-8", errors="ignore")) > MAX_CINEMA_PACK_BYTES:
        return [], ["导入文件超过 512KB 上限"]
    if text[:128].lower().startswith(("<!doctype", "<html", "<head", "<body", "<script")):
        return [], ["订阅源返回了 HTML 页面而非有效 JSON 片源清单"]
    try:
        data = json.loads(text)
    except ValueError as exc:
        return [], [f"JSON 解析失败：{exc}"]

    candidates: list[dict] = []
    if isinstance(data, list):
        candidates = [x for x in data if isinstance(x, dict)]
    elif isinstance(data, dict):
        if isinstance(data.get("sources"), list):
            candidates = [x for x in data["sources"] if isinstance(x, dict)]
        elif isinstance(data.get("sites"), list):
            for st in data["sites"]:
                if isinstance(st, dict) and (st.get("api") or st.get("endpoint")):
                    api = str(st.get("api") or st.get("endpoint") or "").strip()
                    if api.startswith(("http://", "https://")):
                        inferred_kind = "maccms_xml" if ("/at/xml" in api.lower() or api.lower().endswith(".xml")) else "maccms_json"
                        candidates.append({
                            "id": str(st.get("key") or st.get("id") or ""),
                            "name": str(st.get("name") or st.get("key") or "导入片源"),
                            "kind": str(st.get("kind") or inferred_kind),
                            "endpoint": api,
                            "enabled": True,
                            "note": str(st.get("note") or "从 JSON 源清单导入"),
                            "role": "both",
                        })
        elif isinstance(data.get("api_site"), dict):
            for key, cfg in data["api_site"].items():
                if isinstance(cfg, dict) and cfg.get("api"):
                    api_u = str(cfg["api"]).strip()
                    inferred_kind = "maccms_xml" if ("/at/xml" in api_u.lower() or api_u.lower().endswith(".xml")) else "maccms_json"
                    candidates.append({
                        "id": str(key),
                        "name": str(cfg.get("name") or key),
                        "kind": str(cfg.get("kind") or inferred_kind),
                        "endpoint": api_u,
                        "enabled": True,
                        "note": "从 api_site 清单导入",
                        "role": "both",
                    })
        elif data.get("endpoint") or data.get("api"):
            candidates = [data]

    out: list[CinemaSource] = []
    errs: list[str] = []
    seen_ep: set[str] = set()
    for item in candidates:
        src = _deserialize_source(item)
        if src is None:
            continue
        ok, why = validate_cinema_endpoint(src.endpoint)
        if not ok:
            errs.append(f"{src.name}: {why}")
            continue
        ep_key = src.endpoint.rstrip("/").lower()
        if ep_key in seen_ep:
            continue
        seen_ep.add(ep_key)
        out.append(replace(src, is_builtin=False))
        if len(out) >= MAX_CINEMA_SOURCES:
            break
    if not out and not errs:
        errs.append("未在 JSON 中找到有效的 http/https 片源（支持 sources / sites / api_site / 数组格式）")
    return out, errs


def fetch_remote_vod_subscription(
    url: str,
    *,
    proxy: str | None = None,
    timeout: float = 10.0,
) -> tuple[list[CinemaSource], list[str]]:
    """Fetch a remote JSON VOD source subscription (COZONE pack / TVBox / MoonTV / LibreTV)."""
    ok, why = validate_cinema_endpoint(url)
    if not ok:
        return [], [f"订阅地址无效：{why}"]
    import requests

    sess = requests.Session()
    sess.trust_env = False
    sess.headers["User-Agent"] = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
    )
    if proxy:
        sess.proxies = {"http": proxy, "https": proxy}
    try:
        r = sess.get(url.strip(), timeout=timeout, stream=True)
        try:
            if r.status_code != 200:
                return [], [f"订阅源返回 HTTP {r.status_code}"]
            buf = bytearray()
            for ch in r.iter_content(chunk_size=32768):
                if ch:
                    buf.extend(ch)
                    if len(buf) > MAX_CINEMA_PACK_BYTES:
                        return [], ["订阅文件超过 512KB 上限"]
            raw_text = buf.decode("utf-8", errors="replace")
        finally:
            r.close()
    except Exception as exc:
        return [], [f"拉取订阅失败：{exc}"]
    finally:
        sess.close()
    return parse_imported_vod_json(raw_text)


class CinemaSourceStore:
    """Isolated JSON persistence for Cinema sites, resolvers & remote subscriptions under app_dir()/cinema_sources.json."""

    def __init__(self, base_dir: Path | None = None):
        self._dir = Path(base_dir) if base_dir is not None else app_dir()
        self.path = self._dir / CINEMA_STORE_FILENAME

    def _read_raw_dict(self) -> dict:
        if not self.path.is_file():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def load_subscriptions(self) -> list[str]:
        raw = self._read_raw_dict()
        subs = raw.get("subscriptions")
        if not isinstance(subs, list):
            return []
        out: list[str] = []
        for u in subs:
            us = str(u or "").strip()
            if us and us not in out:
                out.append(us)
        return out[:20]

    def save_subscriptions(self, urls: Iterable[str]) -> None:
        sources = self.load()
        clean: list[str] = []
        for u in urls:
            us = str(u or "").strip()
            if us and us not in clean:
                clean.append(us)
        self.save(sources, subscriptions=clean[:20])

    def load(self) -> list[CinemaSource]:
        defaults = list(default_cinema_sources())
        if not self.path.is_file():
            return defaults
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            return defaults
        schema = int(raw.get("schema") or 0) if isinstance(raw, dict) else 0
        items = raw.get("sources") if isinstance(raw, dict) else None
        if not isinstance(items, list) or not items:
            return defaults

        # Migrate schema v1..v7 -> v8 seamlessly: preserve user custom non-placeholder sources & enabled choices
        if schema < CINEMA_STORE_SCHEMA:
            user_custom: list[CinemaSource] = []
            default_ids = {s.id for s in defaults}
            prev_enabled = {
                str(e.get("id") or ""): bool(e.get("enabled", True))
                for e in items
                if isinstance(e, dict) and e.get("id")
            }
            for entry in items:
                src = _deserialize_source(entry)
                if src is None or src.is_builtin or src.id in default_ids:
                    continue
                if "example.com" in src.endpoint.lower():
                    continue
                ok_ep, _why = validate_cinema_endpoint(src.endpoint)
                if not ok_ep:
                    continue
                user_custom.append(src)
            upgraded_defaults = [
                replace(s, enabled=prev_enabled.get(s.id, s.enabled))
                if s.id in prev_enabled and s.id not in ("archive_public_cinema", "vod_jszy")
                else s
                for s in defaults
            ]
            migrated = upgraded_defaults + user_custom
            try:
                subs = raw.get("subscriptions") if isinstance(raw.get("subscriptions"), list) else []
                self.save(migrated, subscriptions=subs)
            except Exception:
                pass
            return migrated

        out: list[CinemaSource] = []
        seen: set[str] = set()
        seen_eps: set[str] = set()
        for entry in items:
            src = _deserialize_source(entry)
            if src is not None and src.id not in seen and validate_cinema_endpoint(src.endpoint)[0]:
                seen.add(src.id)
                seen_eps.add(src.endpoint.rstrip("/").lower())
                out.append(src)
        if not out:
            return defaults

        # Seamlessly merge newly added v1.1.0+ built-in sources into legacy v8 user configs
        # without overwriting user-disabled built-ins or custom sources.
        builtin_rev = int(raw.get("builtin_rev") or 0) if isinstance(raw, dict) else 0
        if builtin_rev < CINEMA_BUILTIN_CATALOG_REV:
            merged_new = False
            for d_src in defaults:
                ep_norm = d_src.endpoint.rstrip("/").lower()
                if d_src.id not in seen and ep_norm not in seen_eps:
                    seen.add(d_src.id)
                    seen_eps.add(ep_norm)
                    out.append(d_src)
                    merged_new = True
            if merged_new or "builtin_rev" not in raw:
                try:
                    subs = raw.get("subscriptions") if isinstance(raw.get("subscriptions"), list) else []
                    self.save(out, subscriptions=subs)
                except Exception:
                    pass
        return out

    def save(self, sources: Iterable[CinemaSource], *, subscriptions: Iterable[str] | None = None) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        dedup: list[CinemaSource] = []
        seen: set[str] = set()
        for src in sources:
            if src.id in seen or not validate_cinema_endpoint(src.endpoint)[0]:
                continue
            seen.add(src.id)
            dedup.append(src)
            if len(dedup) >= MAX_CINEMA_SOURCES:
                break
        subs_list = list(subscriptions) if subscriptions is not None else self.load_subscriptions()
        payload = {
            "schema": CINEMA_STORE_SCHEMA,
            "builtin_rev": CINEMA_BUILTIN_CATALOG_REV,
            "sources": [_serialize_source(s) for s in dedup],
            "subscriptions": subs_list[:20],
        }
        payload_text = json.dumps(payload, ensure_ascii=False, indent=2)
        _atomic_write_validated_json(
            self.path,
            payload_text,
            expected_schema=CINEMA_STORE_SCHEMA,
            expected_source_count=len(dedup),
        )

    def export_pack_json(self, sources: Iterable[CinemaSource]) -> str:
        payload = {
            "schema": CINEMA_PACK_SCHEMA,
            "sources": [_serialize_source(s) for s in sources],
        }
        return json.dumps(payload, ensure_ascii=False, indent=2)

    def export_pack_to_file(self, target_path: str | Path, sources: Iterable[CinemaSource]) -> Path:
        """Atomically export a validated source-pack JSON file via owned same-dir temp file + os.replace."""
        src_list = list(sources)
        payload_text = self.export_pack_json(src_list)
        return _atomic_write_validated_json(
            Path(target_path),
            payload_text,
            expected_schema=CINEMA_PACK_SCHEMA,
            expected_source_count=len(src_list),
        )
