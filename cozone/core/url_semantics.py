"""Fine-grained URL parameter semantics, mirror host canonicalization, and tracking query scrubber."""
from __future__ import annotations

from dataclasses import dataclass
import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from . import router

MIRROR_HOST_MAP: dict[str, str] = {
    "vxtiktok.com": "www.tiktok.com",
    "fxtiktok.com": "www.tiktok.com",
    "tnktok.com": "www.tiktok.com",
    "offtik.com": "www.tiktok.com",
    "ddinstagram.com": "www.instagram.com",
    "instagramez.com": "www.instagram.com",
    "nitter.poast.org": "x.com",
    "nitter.privacydev.net": "x.com",
    "xcancel.com": "x.com",
    "twiiit.com": "x.com",
}

_COMMON_TRACKERS: frozenset[str] = frozenset({
    "spm_id_from", "vd_source", "buvid", "from_spmid", "is_story_h5",
    "share_source", "share_medium", "share_plat", "share_session_id",
    "share_tag", "share_times", "unique_k", "bbid",
    "si", "igshid", "fbclid", "gclid", "mc_cid", "mc_eid",
})
_TIME_EXPR_RE = re.compile(r"^(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s?)?$", re.I)


def parse_time_seconds(raw: str) -> int | None:
    """Parse ``?t=90``, ``?t=1m30s``, or ``?t=1h2m3s`` into integer seconds (>= 1)."""
    s = str(raw or "").strip()
    if not s:
        return None
    if s.isdigit():
        val = int(s)
        return val if val > 0 else None
    m = _TIME_EXPR_RE.fullmatch(s)
    if not m or not any(m.groups()):
        return None
    h = int(m.group(1) or 0)
    mi = int(m.group(2) or 0)
    sec = int(m.group(3) or 0)
    total = h * 3600 + mi * 60 + sec
    return total if total > 0 else None


def format_timestamp(seconds: int) -> str:
    sec = max(0, int(seconds))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def normalize_mirror_and_clean_url(url: str) -> str:
    """Rewrite alternative privacy/embed mirror hosts to canonical hosts and strip tracking params."""
    raw = str(url or "").strip()
    if not raw or raw.lower().startswith("magnet:"):
        return raw
    try:
        sp = urlsplit(raw if "://" in raw else "https://" + raw)
    except ValueError:
        return raw
    host = (sp.hostname or "").lower()
    bare = host[4:] if host.startswith("www.") else host
    new_host = MIRROR_HOST_MAP.get(host) or MIRROR_HOST_MAP.get(bare)
    netloc = sp.netloc
    if new_host:
        netloc = new_host if sp.port is None else f"{new_host}:{sp.port}"

    eff_host = (new_host or host).lower()
    is_x = eff_host in ("x.com", "twitter.com") or eff_host.endswith(".twitter.com")
    kept_q: list[tuple[str, str]] = []
    for k, v in parse_qsl(sp.query, keep_blank_values=True):
        kl = k.lower()
        if kl.startswith("utm_") or kl in _COMMON_TRACKERS:
            continue
        if is_x and kl in ("s", "t"):
            continue
        kept_q.append((k, v))

    return urlunsplit((sp.scheme, netloc, sp.path, urlencode(kept_q), sp.fragment))


@dataclass(frozen=True)
class UrlSemantics:
    raw_url: str
    clean_url: str
    platform: str
    bili_part: int | None = None
    yt_start_seconds: int | None = None
    yt_subtitles_hint: bool = False
    normalized_mirror: bool = False
    summary: str = ""


def parse_url_semantics(url: str) -> UrlSemantics:
    """Inspect fine-grained Bilibili/YouTube/Mirror semantics cleanly without breaking Route identities."""
    raw = str(url or "").strip()
    clean = normalize_mirror_and_clean_url(raw)
    normalized_mirror = False
    try:
        h_raw = (urlsplit(raw if "://" in raw else "https://" + raw).hostname or "").lower()
        h_cln = (urlsplit(clean if "://" in clean else "https://" + clean).hostname or "").lower()
        normalized_mirror = bool(h_raw and h_cln and h_raw != h_cln)
    except ValueError:
        pass

    route = router.safe_classify(clean)
    plat = route.platform.value
    bili_part: int | None = None
    yt_start: int | None = None
    yt_sub = False
    notes: list[str] = []

    try:
        sp = urlsplit(clean if "://" in clean else "https://" + clean)
        q = dict(parse_qsl(sp.query, keep_blank_values=True))
    except ValueError:
        q = {}
        sp = None

    if normalized_mirror:
        notes.append("镜像已转正链")
    if plat == "bilibili":
        p_raw = str(q.get("p") or "").strip()
        if p_raw.isdigit() and int(p_raw) > 0:
            bili_part = int(p_raw)
            notes.append(f"B站第 {bili_part}P 分集")
    elif plat == "youtube":
        if route.kind.value == "single":
            yt_sub = True
        t_raw = str(q.get("t") or q.get("start") or "").strip()
        if not t_raw and sp is not None and sp.fragment:
            m_ft = re.search(r"(?:^|[&?])t=([^&]+)", sp.fragment)
            if m_ft:
                t_raw = m_ft.group(1)
        sec = parse_time_seconds(t_raw)
        if sec is not None:
            yt_start = sec
            notes.append(f"定位时间 {format_timestamp(sec)}")
        if yt_sub:
            notes.append("支持双语字幕")

    return UrlSemantics(
        raw_url=raw,
        clean_url=clean,
        platform=plat,
        bili_part=bili_part,
        yt_start_seconds=yt_start,
        yt_subtitles_hint=yt_sub,
        normalized_mirror=normalized_mirror,
        summary=" · ".join(notes),
    )
