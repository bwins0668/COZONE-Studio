"""Immutable data models for 6-netdisk aggregation search (no Qt or network imports)."""
from __future__ import annotations

from dataclasses import asdict, dataclass, replace
import hashlib
import re
from typing import Iterable
from urllib.parse import parse_qsl, urlencode, urlsplit

NETDISK_PLATFORMS: tuple[str, ...] = ("quark", "baidu", "aliyun", "uc", "pan123", "lanzou", "ctfile")
EXTRA_NETDISK_PLATFORMS: tuple[str, ...] = (
    "xunlei", "cloud189", "cloud139", "pikpak", "gofile", "pixeldrain", "mediafire", "gdrive",
)
ALL_NETDISK_FILTER_PLATFORMS: tuple[str, ...] = (*NETDISK_PLATFORMS, *EXTRA_NETDISK_PLATFORMS)
ALL_SEARCH_PLATFORMS: tuple[str, ...] = (*ALL_NETDISK_FILTER_PLATFORMS, "bt")

NETDISK_LABELS: dict[str, str] = {
    "quark": "夸克网盘",
    "baidu": "百度网盘",
    "aliyun": "阿里云盘",
    "uc": "UC网盘",
    "pan123": "123云盘",
    "lanzou": "蓝奏云",
    "ctfile": "城通网盘",
    "xunlei": "迅雷云盘",
    "cloud189": "天翼云盘",
    "cloud139": "移动云盘",
    "pikpak": "PikPak",
    "gofile": "Gofile",
    "pixeldrain": "Pixeldrain",
    "mediafire": "MediaFire",
    "gdrive": "Google Drive",
    "bt": "BT / 磁力",
}

PANSOU_TYPE_TO_PLATFORM: dict[str, str] = {
    "quark": "quark",
    "baidu": "baidu",
    "aliyun": "aliyun",
    "aliyundrive": "aliyun",
    "alipan": "aliyun",
    "uc": "uc",
    "123": "pan123",
    "123pan": "pan123",
    "pan123": "pan123",
    "lanzou": "lanzou",
    "lanzoux": "lanzou",
    "ctfile": "ctfile",
    "xunlei": "xunlei",
    "thunder": "xunlei",
    "189": "cloud189",
    "tianyi": "cloud189",
    "cloud189": "cloud189",
    "139": "cloud139",
    "caiyun": "cloud139",
    "cloud139": "cloud139",
    "yidong": "cloud139",
    "pikpak": "pikpak",
    "mypikpak": "pikpak",
    "gofile": "gofile",
    "pixeldrain": "pixeldrain",
    "mediafire": "mediafire",
    "gdrive": "gdrive",
    "google": "gdrive",
    "magnet": "bt",
}

PLATFORM_TO_PANSOU_TYPE: dict[str, str] = {
    "quark": "quark",
    "baidu": "baidu",
    "aliyun": "aliyun",
    "uc": "uc",
    "pan123": "123",
    "lanzou": "lanzou",
    "ctfile": "ctfile",
    "xunlei": "xunlei",
    "cloud189": "tianyi",
    "cloud139": "139",
    "pikpak": "pikpak",
    "gofile": "gofile",
    "pixeldrain": "pixeldrain",
    "mediafire": "mediafire",
    "gdrive": "gdrive",
    "bt": "magnet",
}

PLATFORM_TO_PANSEARCH_TYPE: dict[str, str] = {
    "quark": "quark",
    "baidu": "baidu",
    "aliyun": "aliyundrive",
    "uc": "uc",
    "pan123": "123",
    "xunlei": "xunlei",
}

SOURCE_KINDS: tuple[str, ...] = (
    "pansearch_web",
    "pansou_api",
    "wp_json",
    "html_detail_web",
    "tg_web",
    "github_lanzou",
    "custom_json",
    "rss_atom_web",
    "discourse_api",
)

LOGIN_FREE_PLATFORMS: frozenset[str] = frozenset({"lanzou", "ctfile"})

VALIDITY_UNKNOWN = "unknown"
VALIDITY_VALID = "valid"
VALIDITY_EXPIRED = "expired"
VALIDITY_CHALLENGE = "challenge"

AVAILABILITY_TIERS: tuple[str, ...] = ("L1", "L2", "L3", "L4")
AVAILABILITY_TIER_LABELS: dict[str, str] = {
    "L1": "L1 直接可下",
    "L2": "L2 账号/工坊可下",
    "L3": "L3 需提取码/验证",
    "L4": "L4 失效/疑似广告",
}

MAX_NETDISK_SOURCES = 64
MAX_NETDISK_HITS = 2000

FORMAT_CATEGORY_EXTENSIONS: dict[str, frozenset[str]] = {
    "video": frozenset({"mp4", "mkv", "avi", "mov", "wmv", "flv", "webm", "m4v", "ts", "m2ts", "rmvb", "vob", "iso"}),
    "audio": frozenset({"flac", "ape", "wav", "dsf", "dff", "alac", "aac", "mp3", "ogg", "opus", "m4a", "wma"}),
    "ebook": frozenset({"pdf", "epub", "mobi", "azw3", "djvu", "txt", "doc", "docx", "ppt", "pptx", "xls", "xlsx", "md", "chm"}),
    "software": frozenset({"exe", "msi", "apk", "apks", "xapk", "dmg", "pkg", "deb", "rpm", "appimage", "ipa", "crx", "xpi"}),
    "archive": frozenset({"zip", "7z", "rar", "tar", "gz", "bz2", "xz", "zst", "cab"}),
}
FORMAT_CATEGORY_LABELS: dict[str, str] = {
    "video": "视频/镜像",
    "audio": "音频/无损",
    "ebook": "电子书/文档",
    "software": "软件/安装包",
    "archive": "压缩包",
}

_SIZE_PARSE_RE = re.compile(
    r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)\s*(bytes?|B|KB|MB|GB|TB|PB|EB|KiB|MiB|GiB|TiB|PiB|EiB|[KMGTPE])(?![A-Za-z0-9])",
    re.I,
)
_EXT_TOKEN_RE = re.compile(
    r"(?:(?<=\.)|(?<=[\s(/\[【_-])|^)(mp4|mkv|avi|mov|wmv|flv|webm|m4v|ts|m2ts|rmvb|iso|"
    r"flac|ape|wav|dsf|dff|alac|aac|mp3|ogg|opus|m4a|"
    r"pdf|epub|mobi|azw3|djvu|txt|docx?|pptx?|xlsx?|chm|"
    r"exe|msi|apks?|xapk|dmg|pkg|deb|rpm|appimage|ipa|"
    r"zip|7z|rar|tar|gz|xz)(?=$|[\s)\]】_,.;:!?\-+])",
    re.I,
)
_VIDEO_HINT_RE = re.compile(r"(?:4k|2160p|1080p|720p|hevc|x265|x264|remux|bluray|bdmv|web-dl|hdrip|国粤双语|中文字幕)", re.I)
_AUDIO_HINT_RE = re.compile(r"(?:无损音乐|hires|dsd\d*|flac|dts|母带)", re.I)
_EBOOK_HINT_RE = re.compile(r"(?:电子书|全集txt|pdf版|扫描版|kindle)", re.I)
_SW_HINT_RE = re.compile(r"(?:绿色版|便携版|portable|安装版|破解版|x64|win64|macos|android版)", re.I)
_REL_DATE_RE = re.compile(r"^\s*(今天|今日|昨天|昨日|前天|(\d+)\s*(?:天|日|小时|分钟|周|个月|月)前)\s*$")


def parse_size_bytes(raw: object) -> int | None:
    """Parse size numbers or human strings like '1.25 GB' / '500M' into non-negative byte counts."""
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int):
        return raw if 0 <= raw <= 2**63 - 1 else None
    if isinstance(raw, float):
        if raw != raw or raw < 0 or raw > 2**63 - 1:
            return None
        return int(raw)
    text = str(raw).strip()
    if not text or text.lower() in ("n", "ng", "null", "none", "-", "—", "未知", "unknown"):
        return None
    if text.isdecimal() and len(text) <= 19:
        val = int(text)
        return val if val <= 2**63 - 1 else None
    m = _SIZE_PARSE_RE.search(text)
    if not m:
        return None
    num = float(m.group(1))
    unit = m.group(2).upper()
    power = 0 if unit in ("B", "BYTE", "BYTES") else ("KMGTPE".find(unit[0]) + 1)
    if power < 0:
        return None
    total = int(num * (1024**power))
    return total if 0 <= total <= 2**63 - 1 else None


def format_size_compact(size_bytes: int | None, fallback: str = "") -> str:
    """Format byte count as concise display label, falling back cleanly."""
    if size_bytes is None or size_bytes < 0:
        return fallback.strip() if fallback else "—"
    value = float(size_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB", "PB"):
        if value < 1024 or unit == "PB":
            if unit == "B":
                return f"{int(value)} {unit}"
            num_s = f"{value:.2f}".rstrip("0").rstrip(".")
            return f"{num_s} {unit}"
        value /= 1024
    return fallback.strip() if fallback else "—"


def parse_date_timestamp(raw: str, *, now_ts: float | None = None) -> float | None:
    """Parse ISO/CN/relative date text into a UTC epoch timestamp for reliable sorting & age filtering."""
    from datetime import datetime, timedelta, timezone

    s = (raw or "").strip()
    if not s:
        return None
    m_rel = _REL_DATE_RE.match(s)
    if m_rel:
        import time as _t

        now = float(now_ts) if now_ts is not None else _t.time()
        head = m_rel.group(1)
        if head in ("今天", "今日"):
            return now
        if head in ("昨天", "昨日"):
            return now - 86400.0
        if head == "前天":
            return now - 2 * 86400.0
        num = int(m_rel.group(2) or 0)
        if "分钟" in head:
            return now - num * 60.0
        if "小时" in head:
            return now - num * 3600.0
        if "天" in head or "日" in head:
            return now - num * 86400.0
        if "周" in head:
            return now - num * 7 * 86400.0
        if "月" in head:
            return now - num * 30 * 86400.0
    m = re.search(
        r"(19\d{2}|20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})日?(?:[ T](\d{1,2}):(\d{2})(?::(\d{2}))?(?:Z|([+-]\d{2}:?\d{2}))?)?",
        s,
    )
    if not m:
        return None
    try:
        year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
        hour = int(m.group(4) or 0)
        minute = int(m.group(5) or 0)
        second = int(m.group(6) or 0)
        tz_s = m.group(7)
        tz = timezone.utc
        if tz_s:
            digits = tz_s[1:].replace(":", "")
            sign = 1 if tz_s[0] == "+" else -1
            tz = timezone(timedelta(hours=int(digits[:2]) * sign, minutes=int(digits[2:]) * sign))
        dt = datetime(year, month, day, hour, minute, second, tzinfo=tz)
        return dt.timestamp()
    except Exception:
        return None


def normalize_date_text(raw: str, *, now_ts: float | None = None) -> str:
    """Normalize arbitrary date strings into compact YYYY-MM-DD[ HH:MM] when unambiguous."""
    s = (raw or "").strip()
    if not s or s.startswith("0001-01-01"):
        return ""
    if "T" in s and re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}", s):
        return s[:16].replace("T", " ")
    m_rel = _REL_DATE_RE.match(s)
    if m_rel:
        ts = parse_date_timestamp(s, now_ts=now_ts)
        if ts is not None:
            from datetime import datetime, timezone

            return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")
    m = re.search(r"(19\d{2}|20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})日?(?:[ T](\d{1,2}):(\d{2}))?", s)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        base = f"{y:04d}-{mo:02d}-{d:02d}"
        if m.group(4) is not None and m.group(5) is not None:
            return f"{base} {int(m.group(4)):02d}:{int(m.group(5)):02d}"
        return base
    return s[:19]


def extract_formats_and_category(title: str, *, raw_hint: str = "") -> tuple[tuple[str, ...], str]:
    """Infer file formats (extensions) and coarse resource category from title/filename text."""
    blob = f"{title or ''} {raw_hint or ''}".strip()
    if not blob:
        return (), ""
    found: list[str] = []
    seen: set[str] = set()
    for m in _EXT_TOKEN_RE.finditer(blob):
        ext = m.group(1).lower()
        if ext not in seen:
            seen.add(ext)
            found.append(ext)
    cat = ""
    for candidate_cat in ("software", "ebook", "audio", "video"):
        exts = FORMAT_CATEGORY_EXTENSIONS[candidate_cat]
        if any(e in exts for e in found):
            cat = candidate_cat
            break
    if not cat:
        if _SW_HINT_RE.search(blob):
            cat = "software"
        elif _AUDIO_HINT_RE.search(blob):
            cat = "audio"
        elif _EBOOK_HINT_RE.search(blob):
            cat = "ebook"
        elif _VIDEO_HINT_RE.search(blob):
            cat = "video"
        elif any(e in FORMAT_CATEGORY_EXTENSIONS["archive"] for e in found):
            cat = "archive"
    return tuple(found[:6]), cat

_LANZOU_HOST_RE = re.compile(r"(?:^|\.)(?:lanzou[a-z]?|lanzn|woozooo)\.(?:com|cn|net)$", re.I)
_XUNLEI_HOST_RE = re.compile(r"(?:^|\.)pan\.xunlei\.com$", re.I)
_CTFILE_HOST_RE = re.compile(
    r"(?:^|\.)(?:ctfile|ctcontents|pipipan|474b|545c|72k|089u|n802|u062|url\d+)\.(?:com|net|cn)$",
    re.I,
)


_ALI_HOST_RE = re.compile(r"(?:^|\.)(?:aliyundrive|alipan)\.com$", re.I)
_PAN123_HOST_RE = re.compile(r"(?:^|\.)(?:123pan|123865|123684|123912)\.(?:com|cn)$", re.I)
_UC_HOST_RE = re.compile(r"(?:^|\.)(?:drive|fast)\.uc\.cn$", re.I)


_KEY_QUERY_PARAMS: frozenset[str] = frozenset({
    "surl", "code", "id", "shareid", "share_id", "fid", "file_id", "link_id", "f", "d", "k", "uk",
})


def canonical_netdisk_key(platform: str, url: str) -> str:
    """Stable deduplication key for a netdisk share URL or magnet URI."""
    raw = (url or "").strip()
    if not raw:
        return ""
    if platform == "bt" or raw.lower().startswith("magnet:"):
        m = re.search(r"xt=urn:btih:([0-9a-zA-Z]{32,40})", raw, re.I)
        if m:
            return "bt:" + m.group(1).lower()
    sp = urlsplit(raw)
    host = (sp.hostname or "").lower()
    path = sp.path.rstrip("/")
    q_pairs = sorted(
        (k.lower(), v)
        for k, v in parse_qsl(sp.query, keep_blank_values=False)
        if k.lower() in _KEY_QUERY_PARAMS and v
    )
    q_suffix = f"?{urlencode(q_pairs)}" if q_pairs else ""
    frag = (sp.fragment or "").strip()
    frag_suffix = ""
    if frag.startswith("/"):
        frag_norm = frag.rstrip("/")
        if frag_norm and frag_norm.lower() not in ("/", "/list/share"):
            frag_suffix = f"#{frag_norm}"
    if host and (path or q_suffix or frag_suffix):
        if _LANZOU_HOST_RE.search(host):
            # Different Lanzou mirror domains share the same /iXXXX share slug
            host = "lanzou"
        elif _ALI_HOST_RE.search(host):
            host = "alipan"
        elif _PAN123_HOST_RE.search(host):
            host = "pan123"
        elif _UC_HOST_RE.search(host):
            host = "uc"
        return f"{platform}:{host}{path}{q_suffix}{frag_suffix}"
    return f"{platform}:{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:24]}"


def normalize_platform(raw_type: str, url: str = "") -> str:
    """Resolve URL host first (unwrapping QR/share wrappers), then raw cloud type string, or ''."""
    if url:
        from . import router as _router

        u = _router.unwrap_share_url(url.strip())
        if u.lower().startswith("magnet:"):
            return "bt"
        host = (urlsplit(u if "://" in u else "https://" + u).hostname or "").lower()
        if host in ("api.qrserver.com", "chart.googleapis.com", "chart.apis.google.com", "api.pwmqr.com", "qr.liantu.com"):
            return ""
        try:
            from . import platforms as PF

            plat = PF.host_owner(host)
            if plat in ALL_SEARCH_PLATFORMS:
                return plat
        except Exception:
            pass
        if _LANZOU_HOST_RE.search(host):
            return "lanzou"
        if _XUNLEI_HOST_RE.search(host):
            return "xunlei"
        if _CTFILE_HOST_RE.search(host):
            return "ctfile"
        if host:
            # Explicit unknown HTTP URL must not inherit a mismatched raw_type label (e.g. QR/ad images)
            key = (raw_type or "").strip().lower()
            if not key or "qr" in u.lower() or u.lower().endswith((".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg")):
                return ""
    key = (raw_type or "").strip().lower()
    if key in PANSOU_TYPE_TO_PLATFORM:
        return PANSOU_TYPE_TO_PLATFORM[key]
    return ""


@dataclass(frozen=True)
class NetdiskSource:
    id: str
    name: str
    kind: str
    endpoint: str = ""
    channels: tuple[str, ...] = ()
    platforms: tuple[str, ...] = NETDISK_PLATFORMS
    enabled: bool = True
    needs_proxy: bool = False
    token: str = ""
    note: str = ""

    def to_dict(self) -> dict:
        d = asdict(self)
        d["channels"] = list(self.channels)
        d["platforms"] = list(self.platforms)
        return d

    @classmethod
    def from_dict(cls, value: dict) -> "NetdiskSource":
        if not isinstance(value, dict):
            raise ValueError("网盘搜索源必须是对象")
        sid = str(value.get("id") or "").strip()
        name = str(value.get("name") or "").strip()
        kind = str(value.get("kind") or "").strip()
        if not sid or not name:
            raise ValueError("网盘搜索源缺少 id 或 name")
        if kind not in SOURCE_KINDS:
            raise ValueError(f"不支持的网盘搜索源类型: {kind}")
        raw_channels = value.get("channels") or ()
        if isinstance(raw_channels, str):
            channels = tuple(c.strip().lstrip("@") for c in re.split(r"[\s,;，；]+", raw_channels) if c.strip())
        elif isinstance(raw_channels, (list, tuple)):
            channels = tuple(str(c).strip().lstrip("@") for c in raw_channels if str(c).strip())
        else:
            channels = ()
        raw_plats = value.get("platforms") or NETDISK_PLATFORMS
        if isinstance(raw_plats, (list, tuple)):
            plats = tuple(p for p in (str(x).strip().lower() for x in raw_plats) if p in ALL_SEARCH_PLATFORMS)
        else:
            plats = NETDISK_PLATFORMS
        if not plats:
            plats = NETDISK_PLATFORMS
        return cls(
            id=sid[:128],
            name=name[:128],
            kind=kind,
            endpoint=str(value.get("endpoint") or "").strip()[:2048],
            channels=channels[:64],
            platforms=plats,
            enabled=bool(value.get("enabled", True)),
            needs_proxy=bool(value.get("needs_proxy", False)),
            token=str(value.get("token") or "").strip()[:512],
            note=str(value.get("note") or "").strip()[:512],
        )


@dataclass(frozen=True)
class NetdiskHit:
    platform: str
    title: str
    url: str
    password: str = ""
    size_text: str = ""
    date_text: str = ""
    source_id: str = ""
    source_name: str = ""
    channel: str = ""
    validity: str = VALIDITY_UNKNOWN
    sources: tuple[str, ...] = ()
    size_bytes: int | None = None
    updated_ts: float | None = None
    formats: tuple[str, ...] = ()
    category: str = ""
    validity_reason: str = ""
    verified_at: float = 0.0
    availability_tier: str = ""

    def __post_init__(self) -> None:
        sb = self.size_bytes
        st = (self.size_text or "").strip()
        if sb is None and st:
            sb = parse_size_bytes(st)
            object.__setattr__(self, "size_bytes", sb)
        elif sb is not None and not st:
            object.__setattr__(self, "size_text", format_size_compact(sb))
        if self.updated_ts is None and self.date_text:
            object.__setattr__(self, "updated_ts", parse_date_timestamp(self.date_text))
        fmts = tuple(str(f).strip().lower().lstrip(".") for f in (self.formats or ()) if str(f).strip())
        cat = (self.category or "").strip().lower()
        if not fmts or not cat:
            title_src = "" if self.title == self.url else self.title
            inferred_fmts, inferred_cat = extract_formats_and_category(title_src)
            if not fmts:
                fmts = inferred_fmts
            if not cat:
                cat = inferred_cat
        if fmts != self.formats:
            object.__setattr__(self, "formats", fmts)
        if cat != self.category:
            object.__setattr__(self, "category", cat)

    @property
    def key(self) -> str:
        return canonical_netdisk_key(self.platform, self.url)

    @property
    def platform_label(self) -> str:
        return NETDISK_LABELS.get(self.platform, self.platform)

    @property
    def display_size(self) -> str:
        return format_size_compact(self.size_bytes, self.size_text)

    @property
    def display_formats(self) -> str:
        if self.formats:
            return " ".join(f.upper() for f in self.formats[:3])
        if self.category:
            return FORMAT_CATEGORY_LABELS.get(self.category, self.category)
        return "—"

    def admit_line(self) -> str:
        """Format a single line consumable by StudioHost.admit_text with scoped access code."""
        pwd = (self.password or "").strip()
        if pwd and self.platform in ALL_NETDISK_FILTER_PLATFORMS:
            return f"{self.url} 提取码: {pwd}"
        return self.url

    def with_validity(
        self,
        validity: str,
        *,
        reason: str | None = None,
        verified_at: float | None = None,
        tier: str | None = None,
    ) -> "NetdiskHit":
        if validity not in (VALIDITY_UNKNOWN, VALIDITY_VALID, VALIDITY_EXPIRED, VALIDITY_CHALLENGE):
            validity = VALIDITY_UNKNOWN
        return replace(
            self,
            validity=validity,
            validity_reason=self.validity_reason if reason is None else str(reason)[:128],
            verified_at=self.verified_at if verified_at is None else float(verified_at),
            availability_tier=self.availability_tier if tier is None else str(tier)[:16],
        )

    def to_dict(self) -> dict:
        d = asdict(self)
        d["sources"] = list(self.sources)
        d["formats"] = list(self.formats)
        return d

    @classmethod
    def from_dict(cls, value: dict) -> "NetdiskHit":
        if not isinstance(value, dict):
            raise ValueError("网盘搜索结果必须是对象")
        plat = normalize_platform(str(value.get("platform") or ""), str(value.get("url") or ""))
        if not plat:
            raise ValueError("无法识别结果的网盘平台")
        url = str(value.get("url") or "").strip()
        if not url:
            raise ValueError("搜索结果缺少链接")
        srcs = value.get("sources") or ()
        src_tuple = tuple(str(s) for s in srcs if str(s).strip()) if isinstance(srcs, (list, tuple)) else ()
        raw_fmts = value.get("formats") or ()
        fmt_tuple = tuple(str(f).strip().lower() for f in raw_fmts if str(f).strip()) if isinstance(raw_fmts, (list, tuple)) else ()
        raw_sb = value.get("size_bytes")
        sb = parse_size_bytes(raw_sb) if raw_sb is not None else None
        raw_ts = value.get("updated_ts")
        uts = float(raw_ts) if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool) else None
        raw_va = value.get("verified_at")
        va = float(raw_va) if isinstance(raw_va, (int, float)) and not isinstance(raw_va, bool) else 0.0
        return cls(
            platform=plat,
            title=str(value.get("title") or url).strip()[:512],
            url=url[:4096],
            password=str(value.get("password") or "").strip()[:32],
            size_text=str(value.get("size_text") or "").strip()[:64],
            date_text=str(value.get("date_text") or "").strip()[:64],
            source_id=str(value.get("source_id") or "").strip()[:128],
            source_name=str(value.get("source_name") or "").strip()[:128],
            channel=str(value.get("channel") or "").strip()[:128],
            validity=str(value.get("validity") or VALIDITY_UNKNOWN),
            sources=src_tuple,
            size_bytes=sb,
            updated_ts=uts,
            formats=fmt_tuple,
            category=str(value.get("category") or "").strip()[:32],
            validity_reason=str(value.get("validity_reason") or "").strip()[:128],
            verified_at=va,
            availability_tier=str(value.get("availability_tier") or "").strip()[:16],
        )


def _prefer_validity(a: str, b: str, ar: str, br: str, at: float, bt: float) -> tuple[str, str, float]:
    order = {VALIDITY_UNKNOWN: 0, VALIDITY_CHALLENGE: 1, VALIDITY_VALID: 2, VALIDITY_EXPIRED: 2}
    if at > bt and a != VALIDITY_UNKNOWN:
        return a, ar, at
    if bt > at and b != VALIDITY_UNKNOWN:
        return b, br, bt
    if order.get(b, 0) > order.get(a, 0):
        return b, br, bt
    return a, ar or br, max(at, bt)


def merge_netdisk_hits(hits: Iterable[NetdiskHit], *, limit: int = MAX_NETDISK_HITS) -> tuple[NetdiskHit, ...]:
    """Deduplicate netdisk hits by canonical share key while preserving best metadata."""
    merged: dict[str, NetdiskHit] = {}
    order: list[str] = []
    for hit in hits:
        if not hit.url or hit.platform not in ALL_SEARCH_PLATFORMS:
            continue
        k = hit.key
        if not k:
            continue
        src_tag = hit.source_name or hit.source_id
        if k not in merged:
            if len(order) >= limit:
                break
            order.append(k)
            srcs = tuple(dict.fromkeys((*hit.sources, src_tag))) if src_tag else hit.sources
            merged[k] = replace(hit, sources=srcs)
        else:
            prev = merged[k]
            srcs = tuple(dict.fromkeys((*prev.sources, *hit.sources, *([src_tag] if src_tag else []))))
            # Prefer non-empty password, more descriptive title, and newer date
            title = prev.title
            if (not title or title == prev.url) and hit.title and hit.title != hit.url:
                title = hit.title
            elif len(hit.title) > len(title) and len(title) < 16:
                title = hit.title
            password = prev.password or hit.password
            date_text = max(prev.date_text, hit.date_text) if (prev.date_text and hit.date_text) else (prev.date_text or hit.date_text)
            updated_ts = max(prev.updated_ts or 0.0, hit.updated_ts or 0.0) or None
            size_bytes = prev.size_bytes if prev.size_bytes is not None else hit.size_bytes
            size_text = prev.size_text or hit.size_text
            formats = tuple(dict.fromkeys((*prev.formats, *hit.formats)))[:6]
            category = prev.category or hit.category
            validity, v_reason, v_at = _prefer_validity(
                prev.validity,
                hit.validity,
                prev.validity_reason,
                hit.validity_reason,
                prev.verified_at,
                hit.verified_at,
            )
            tier = prev.availability_tier or hit.availability_tier
            merged[k] = replace(
                prev,
                title=title,
                password=password,
                date_text=date_text,
                size_text=size_text,
                size_bytes=size_bytes,
                updated_ts=updated_ts,
                formats=formats,
                category=category,
                validity=validity,
                validity_reason=v_reason,
                verified_at=v_at,
                availability_tier=tier,
                sources=srcs,
            )
    return tuple(merged[k] for k in order)


@dataclass(frozen=True)
class LocalNetdiskCapability:
    """Snapshot of the user's local netdisk logins and known free cloud quota."""

    logged_in_platforms: frozenset[str] = frozenset()
    baidu_free_bytes: int | None = None
    quark_guest_limit_bytes: int = 50 * 1024 * 1024
    baidu_direct_limit_bytes: int = 50 * 1024 * 1024

    def is_logged_in(self, platform: str) -> bool:
        return platform in self.logged_in_platforms

    def baidu_quota_blocked(self, size_bytes: int | None) -> bool:
        if self.baidu_free_bytes is None:
            return False
        if size_bytes is not None and size_bytes <= self.baidu_direct_limit_bytes:
            return False
        return self.baidu_free_bytes <= (1024 * 1024) or (
            size_bytes is not None and size_bytes > self.baidu_free_bytes
        )


def compute_availability_tier(
    hit: NetdiskHit,
    cap: LocalNetdiskCapability | None = None,
) -> tuple[str, str]:
    """Classify a NetdiskHit into 4 readiness tiers (L1..L4) plus concise actionable reason."""
    reason = str(hit.validity_reason or "")
    if hit.validity == VALIDITY_EXPIRED or hit.availability_tier == "L4" or "广告" in reason or "空壳" in reason:
        return "L4", reason or "分享已取消、失效或疑似引流广告"
    if hit.validity == VALIDITY_CHALLENGE or "需要提取码" in reason or "未匹配" in reason:
        return "L3", reason or "需补充正确提取码或完成人机验证"
    plat = hit.platform
    if plat in (*LOGIN_FREE_PLATFORMS, "cloud189", "cloud139", "gofile", "pixeldrain", "mediafire", "gdrive") or plat == "bt":
        return "L1", "免登录直下" if plat != "bt" else "BT/磁力直连"
    c = cap or LocalNetdiskCapability()
    if plat in ("xunlei", "pikpak"):
        return "L2", "免登探测或用「工坊打开」接管下载"
    if plat in ("quark", "uc"):
        if c.is_logged_in(plat):
            return "L1", f"{hit.platform_label}已登录就绪"
        if hit.size_bytes is None or hit.size_bytes <= c.quark_guest_limit_bytes:
            return "L1", "支持免登游客小文件直下"
        return "L2", "超出游客约 50MB 上限，建议先登录账号"
    if plat == "baidu":
        if not c.is_logged_in("baidu"):
            if hit.size_bytes is not None and hit.size_bytes <= c.baidu_direct_limit_bytes:
                return "L2", "未登录百度（小文件可尝试免登/工坊接管）"
            return "L2", "需在账号中心登录百度网盘后下载"
        if c.baidu_quota_blocked(hit.size_bytes):
            free_mb = max(0, int((c.baidu_free_bytes or 0) // (1024 * 1024)))
            return "L2", f"百度云盘剩余仅 {free_mb} MB，大文件易触发防爆限流（建议优先同组其他网盘）"
        return "L1", "百度账号与空间均已就绪"
    if plat in ("aliyun", "pan123"):
        if c.is_logged_in(plat):
            return "L1", f"{hit.platform_label}已登录就绪"
        return "L2", f"需登录{hit.platform_label}账号后下载"
    return "L2", "需进一步确认账号或提取条件"


def apply_availability_tiers(
    hits: Iterable[NetdiskHit],
    cap: LocalNetdiskCapability | None = None,
) -> tuple[NetdiskHit, ...]:
    """Return hits stamped with L1..L4 availability tiers without overwriting explicit L4 ad flags."""
    out: list[NetdiskHit] = []
    for h in hits:
        tier, hint = compute_availability_tier(h, cap)
        reason = h.validity_reason or hint
        if h.availability_tier == "L4":
            tier = "L4"
        out.append(replace(h, availability_tier=tier, validity_reason=reason[:128]))
    return tuple(out)


def rank_netdisk_hits(
    hits: Iterable[NetdiskHit],
    *,
    source_scores: dict[str, float] | None = None,
    capability: LocalNetdiskCapability | None = None,
) -> tuple[NetdiskHit, ...]:
    """Sort deduplicated hits: live/unexpired first, L1 ready & login-free direct netdisks prioritized."""
    tier_rank = {"L1": 0, "L2": 1, "L3": 2, "": 2, "L4": 4}
    val_rank = {VALIDITY_VALID: 0, VALIDITY_UNKNOWN: 1, VALIDITY_CHALLENGE: 2, VALIDITY_EXPIRED: 3}
    prepared = apply_availability_tiers(hits, capability) if capability is not None else list(hits)
    indexed = list(enumerate(prepared))
    scores = source_scores or {}
    c = capability

    def _quota_pen(h: NetdiskHit) -> int:
        if c is not None and h.platform == "baidu" and (not c.is_logged_in("baidu") or c.baidu_quota_blocked(h.size_bytes)):
            return 1
        return 0

    indexed.sort(
        key=lambda pair: (
            val_rank.get(pair[1].validity, 1),
            tier_rank.get(pair[1].availability_tier, 2),
            _quota_pen(pair[1]),
            0 if pair[1].platform in LOGIN_FREE_PLATFORMS else 1,
            1 if pair[1].platform == "bt" else 0,
            0 if pair[1].password else 1,
            -round(float(scores.get(pair[1].source_id, 0.0)), 2),
            -(pair[1].updated_ts or 0.0),
            pair[0],
        )
    )
    return tuple(h for _, h in indexed)


@dataclass(frozen=True)
class NetdiskFilterOptions:
    platform: str = "all"
    login_free_only: bool = False
    coded_only: bool = False
    hide_expired: bool = False
    allowed_validity: tuple[str, ...] = ()
    format_filter: str = ""  # "", category key (video/audio/ebook/software/archive), or extension e.g. "mkv"
    min_size_bytes: int | None = None
    max_size_bytes: int | None = None
    include_unknown_size: bool = True
    max_age_days: int | None = None
    include_unknown_date: bool = True
    ready_only: bool = False
    text_query: str = ""
    sort_by: str = "smart"  # smart/platform/title/password/source/date/validity/size/format
    descending: bool = False
    now_ts: float | None = None


def match_hit_format(hit: NetdiskHit, fmt_filter: str) -> bool:
    """Return True if *hit* matches a category ('video'/'software'/...) or extension ('mkv'/'pdf'/...)."""
    token = (fmt_filter or "").strip().lower().lstrip(".")
    if not token or token == "all":
        return True
    if token in hit.formats or token == hit.category:
        return True
    cat_exts = FORMAT_CATEGORY_EXTENSIONS.get(token)
    if cat_exts and any(e in cat_exts for e in hit.formats):
        return True
    return False


def filter_and_sort_netdisk_hits(
    hits: Iterable[NetdiskHit],
    options: NetdiskFilterOptions | None = None,
) -> tuple[NetdiskHit, ...]:
    """Filter NetdiskHits on multi-dimensional criteria and apply numeric/date-safe sorting."""
    import time as _t

    opts = options or NetdiskFilterOptions()
    now = float(opts.now_ts) if opts.now_ts is not None else _t.time()
    min_ts = (now - opts.max_age_days * 86400.0) if (opts.max_age_days is not None and opts.max_age_days > 0) else None
    q = (opts.text_query or "").strip().casefold()
    allowed_val = frozenset(opts.allowed_validity or ())

    out: list[NetdiskHit] = []
    for hit in hits:
        if opts.platform and opts.platform != "all" and hit.platform != opts.platform:
            continue
        if opts.login_free_only and hit.platform not in LOGIN_FREE_PLATFORMS:
            continue
        if opts.coded_only and not (hit.password or "").strip():
            continue
        if opts.hide_expired and hit.validity == VALIDITY_EXPIRED:
            continue
        if opts.hide_expired and hit.availability_tier == "L4":
            continue
        if allowed_val and hit.validity not in allowed_val:
            continue
        if opts.ready_only and hit.availability_tier != "L1":
            continue
        if opts.format_filter and opts.format_filter != "all" and not match_hit_format(hit, opts.format_filter):
            continue
        sb = hit.size_bytes
        if sb is None:
            if not opts.include_unknown_size:
                continue
        else:
            if opts.min_size_bytes is not None and opts.min_size_bytes > 0 and sb < opts.min_size_bytes:
                continue
            if opts.max_size_bytes is not None and opts.max_size_bytes > 0 and sb > opts.max_size_bytes:
                continue
        if min_ts is not None:
            if hit.updated_ts is None:
                if not opts.include_unknown_date:
                    continue
            elif hit.updated_ts < min_ts:
                continue
        if q:
            hay = f"{hit.title} {hit.channel} {hit.source_name} {' '.join(hit.formats)}".casefold()
            if q not in hay:
                continue
        out.append(hit)

    sort_by = (opts.sort_by or "smart").lower()
    if sort_by == "smart":
        return tuple(reversed(out)) if opts.descending else tuple(out)
    if sort_by == "size":
        known = [h for h in out if h.size_bytes is not None]
        unknown = [h for h in out if h.size_bytes is None]
        known.sort(key=lambda h: int(h.size_bytes or 0), reverse=opts.descending)
        return tuple(known + unknown)
    if sort_by == "date":
        known = [h for h in out if h.updated_ts is not None or h.date_text]
        unknown = [h for h in out if h.updated_ts is None and not h.date_text]
        known.sort(key=lambda h: (h.updated_ts or 0.0, h.date_text), reverse=opts.descending)
        return tuple(known + unknown)
    key_fns = {
        "platform": lambda h: (h.platform_label, h.title.casefold()),
        "title": lambda h: h.title.casefold(),
        "password": lambda h: (0 if h.password else 1, h.password.casefold()),
        "source": lambda h: (h.channel or h.source_name).casefold(),
        "validity": lambda h: ({VALIDITY_VALID: 0, VALIDITY_UNKNOWN: 1, VALIDITY_CHALLENGE: 2, VALIDITY_EXPIRED: 3}.get(h.validity, 9), h.availability_tier),
        "format": lambda h: (h.display_formats.casefold(), h.title.casefold()),
        "tier": lambda h: (h.availability_tier or "L9", h.platform_label),
    }
    fn = key_fns.get(sort_by)
    if fn is not None:
        out.sort(key=fn, reverse=opts.descending)
    return tuple(out)
