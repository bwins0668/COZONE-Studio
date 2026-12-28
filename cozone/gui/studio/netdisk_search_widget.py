"""Studio Netdisk Aggregation Search Workspace & Source/Channel Manager Dialog."""
from __future__ import annotations

from collections.abc import Iterable
import csv
from dataclasses import replace as _dc_replace
from datetime import datetime, timezone
import hashlib
import io
import json
import logging
import os
from pathlib import Path
import re
import unicodedata
from urllib.parse import parse_qsl, urlencode, urlsplit

from PySide6.QtCore import QModelIndex, QObject, SIGNAL, Qt, Signal
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ...core.input_analysis import apply_netdisk_code
from ...core.netdisk_search_adapters import (
    extract_share_code,
    normalize_share_code,
    search_netdisk_sources,
    strip_code_fragment,
)
from ...core.share_probe import ShareProbeCache, ShareProbeResult, detect_local_capability, probe_netdisk_batch
from ...core.netdisk_search_models import (
    ALL_NETDISK_FILTER_PLATFORMS,
    ALL_SEARCH_PLATFORMS,
    FORMAT_CATEGORY_LABELS,
    LOGIN_FREE_PLATFORMS,
    NETDISK_LABELS,
    VALIDITY_CHALLENGE,
    VALIDITY_EXPIRED,
    VALIDITY_UNKNOWN,
    VALIDITY_VALID,
    LocalNetdiskCapability,
    NetdiskFilterOptions,
    NetdiskHit,
    NetdiskSource,
    apply_availability_tiers,
    filter_and_sort_netdisk_hits,
    rank_netdisk_hits,
)
from ...core.netdisk_search_store import (
    NetdiskSourceStore,
    atomic_write_validated_text,
    format_write_error,
)
from ...core.netdisk_source_health import (
    SHARE_LINK_STATUS_EXPIRED,
    SHARE_LINK_STATUS_LABELS,
    SHARE_LINK_STATUS_UNKNOWN,
    SHARE_LINK_STATUS_VALID,
    SHARE_LINK_STATUS_VALID_WITH_PWD,
    NetdiskHitGroup,
    NetdiskSourceCircuitBreaker,
    NetdiskSourceHealth,
    ShareLinkPrecheckCache,
    ShareLinkPrecheckResult,
    group_netdisk_hits,
    probe_share_link_status,  # noqa: F401
    probe_share_links_batch,
    select_fallback_mirror,
)
from ...core.resource_handoff import encode_thunder_uri, open_in_thunder
from ...core.search_history_store import shared_search_history_store, should_record_query
from ..qthreads import FnWorker, disconnect_all, release
from .discover_admission import ensure_wcag_foreground
from .motion import CollapsibleSection, FadeSlideStack, ShimmerSkeleton
from .theme import studio_theme
from .widgets_dialogs import exec_and_cleanup_menu
from .widgets import (
    EmptyState,
    FloatingActionDock,
    FlowLayout,
    _bind_theme_changed,
    polish_studio_dialog,
    studio_alert,
    style_dialog_buttons,
)
from .netdisk_sources_dialog import (
    _CB_BADGE as _CB_BADGE,
    _CB_ICON_SPEC as _CB_ICON_SPEC,
    _KIND_LABELS as _KIND_LABELS,
    _VALIDITY_LABELS as _VALIDITY_LABELS,
    NetdiskHitTableModel as NetdiskHitTableModel,
    NetdiskSourcesDialog as NetdiskSourcesDialog,
    SourceProbeRecord as SourceProbeRecord,
    VirtualNetdiskTable as VirtualNetdiskTable,
    _ensure_wcag_fg as _ensure_wcag_fg,
    _validity_color as _validity_color,
    _VirtualCellProxy as _VirtualCellProxy,
)

_RESULTS_EXPORT_SCHEMA = "cozone.netdisk-results.v1"
_log = logging.getLogger(__name__)

_PRECHECK_STATUS_ROLE_MAP: dict[str, str] = {
    SHARE_LINK_STATUS_VALID: "ok",
    SHARE_LINK_STATUS_VALID_WITH_PWD: "accent",
    SHARE_LINK_STATUS_EXPIRED: "err",
    SHARE_LINK_STATUS_UNKNOWN: "muted",
}


class _PrecheckHitTableModel(NetdiskHitTableModel):
    """NetdiskHitTableModel subclass surfacing 4-state share-link precheck labels with WCAG AA colors."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._precheck_map: dict[str, ShareLinkPrecheckResult] = {}

    def set_precheck_map(self, precheck_map: dict[str, ShareLinkPrecheckResult]) -> None:
        self._precheck_map = dict(precheck_map or {})

    def _hit_for_row(self, row: int) -> NetdiskHit | None:
        if self._grouped:
            if 0 <= row < len(self._groups):
                return self._groups[row].best_hit
            return None
        if 0 <= row < len(self._hits):
            return self._hits[row]
        return None

    def data(self, index: QModelIndex, role: int = Qt.DisplayRole):
        if not index.isValid():
            return None
        row, col = index.row(), index.column()
        hit = self._hit_for_row(row)
        if hit is not None:
            if col == 0 and role == Qt.DisplayRole and not self._grouped and hit.platform == "115":
                return "115网盘"
            if col == 5:
                pre = self._precheck_map.get(hit.key)
                if pre is not None:
                    if role == Qt.DisplayRole:
                        return SHARE_LINK_STATUS_LABELS.get(pre.status, pre.label or "待验")
                    if role == Qt.ToolTipRole:
                        return pre.reason or SHARE_LINK_STATUS_LABELS.get(pre.status, "待验")
                    if role == Qt.ForegroundRole:
                        token_role = _PRECHECK_STATUS_ROLE_MAP.get(pre.status, "muted")
                        return _ensure_wcag_fg(studio_theme.token(token_role))
        return super().data(index, role)

QUICK_PROVIDER_PILLS: tuple[tuple[str, str], ...] = (
    ("all", "全部"),
    ("quark", "夸克"),
    ("aliyun", "阿里"),
    ("baidu", "百度"),
    ("xunlei", "迅雷"),
    ("uc", "UC"),
)
_QUICK_PROVIDER_KEYS: frozenset[str] = frozenset(k for k, _ in QUICK_PROVIDER_PILLS)

_NORM_TITLE_PREFIX_RE = re.compile(
    r"^(?:\s*[\[\【(（]\s*(?:夸克|阿里|百度|迅雷|uc|123|蓝奏|城通|天翼|移动|网盘|云盘|资源|分享|转发|更新|直链|免登)[^\]】)）]{0,8}[\]】)）]\s*)+",
    re.I,
)
_NORM_TITLE_CODE_RE = re.compile(
    r"(?:[\s(\[【（,，·•\-_|]*?(?:提取码|访问码|密码|口令|pwd)\s*[:：=\s]*[0-9a-zA-Z]{4,8}[\)\]】）]*)+$",
    re.I,
)
_NORM_TITLE_NOISE_RE = re.compile(r"[\[\]【】()（）《》<>·•\-_|/:：,，。!！?？\s]+")
_LANZOU_MIRROR_RE = re.compile(r"(?:^|\.)(?:lanzou[a-z]?|lanzn|woozooo)\.(?:com|cn|net)$", re.I)
_ALI_MIRROR_RE = re.compile(r"(?:^|\.)(?:aliyundrive|alipan)\.com$", re.I)
_PAN123_MIRROR_RE = re.compile(r"(?:^|\.)(?:123pan|123865|123684|123912)\.(?:com|cn)$", re.I)
_UC_MIRROR_RE = re.compile(r"(?:^|\.)(?:drive|fast)\.uc\.cn$", re.I)
_BAIDU_INIT_RE = re.compile(r"^/share/init$", re.I)
_URL_IDENTITY_PARAMS: frozenset[str] = frozenset({
    "surl", "id", "shareid", "share_id", "fid", "file_id", "link_id", "f", "d", "k", "uk",
})
_VALIDITY_PREF_ORDER: dict[str, int] = {
    VALIDITY_UNKNOWN: 0,
    VALIDITY_CHALLENGE: 1,
    VALIDITY_VALID: 2,
    VALIDITY_EXPIRED: 2,
}
_VALIDITY_QUALITY_ORDER: dict[str, int] = {
    VALIDITY_EXPIRED: 0,
    VALIDITY_CHALLENGE: 1,
    VALIDITY_UNKNOWN: 2,
    VALIDITY_VALID: 3,
}
_TIER_QUALITY_ORDER: dict[str, int] = {"L4": 0, "L3": 1, "": 1, "L2": 2, "L1": 3}


def normalize_netdisk_url(url: str, platform: str = "") -> str:
    """Return a canonical normalized URL key across netdisk mirror domains, schemes, and tracking params."""
    raw = str(url or "").strip()
    if not raw:
        return ""
    clean = strip_code_fragment(raw)
    plat = str(platform or "").strip().lower()
    if plat == "bt" or clean.lower().startswith("magnet:"):
        m = re.search(r"xt=urn:btih:([0-9a-zA-Z]{32,40})", clean, re.I)
        if m:
            return f"bt:{m.group(1).lower()}"
        return f"bt:{clean.lower()}"
    sp = urlsplit(clean if "://" in clean else f"https://{clean}")
    host = (sp.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    path = re.sub(r"/{2,}", "/", sp.path).rstrip("/")
    raw_q = parse_qsl(sp.query, keep_blank_values=False)
    q_pairs: list[tuple[str, str]] = []
    if host == "pan.baidu.com" and _BAIDU_INIT_RE.match(path):
        surl = next((v.strip() for k, v in raw_q if k.lower() == "surl" and v.strip()), "")
        if surl:
            path = f"/s/{surl if surl.startswith('1') else '1' + surl}"
            raw_q = [(k, v) for k, v in raw_q if k.lower() != "surl"]
    for k, v in raw_q:
        kl = k.lower()
        if kl in _URL_IDENTITY_PARAMS and v.strip():
            q_pairs.append((kl, v.strip()))
    q_pairs.sort()
    q_suffix = f"?{urlencode(q_pairs)}" if q_pairs else ""
    frag = (sp.fragment or "").strip()
    frag_suffix = ""
    if frag.startswith("/"):
        frag_base = frag.split("?", 1)[0].rstrip("/")
        if frag_base and frag_base.lower() not in ("/", "/list/share"):
            frag_suffix = f"#{frag_base}"
    if host and (path or q_suffix or frag_suffix):
        if _LANZOU_MIRROR_RE.search(host):
            host = "lanzou"
        elif _ALI_MIRROR_RE.search(host):
            host = "alipan"
        elif _PAN123_MIRROR_RE.search(host):
            host = "pan123"
        elif _UC_MIRROR_RE.search(host):
            host = "uc"
        return f"{plat}:{host}{path}{q_suffix}{frag_suffix}"
    return f"{plat}:{hashlib.sha256(clean.encode('utf-8')).hexdigest()[:24]}"


def normalize_netdisk_title(title: str, *, url: str = "") -> str:
    """Normalize a netdisk hit title for cross-source deduplication (case/width/punctuation insensitive)."""
    raw = str(title or "").strip()
    if not raw:
        return ""
    clean_u = strip_code_fragment(str(url or "").strip())
    if raw == str(url or "").strip() or (clean_u and raw == clean_u):
        return ""
    stripped = _NORM_TITLE_CODE_RE.sub("", raw).strip()
    stripped = _NORM_TITLE_PREFIX_RE.sub("", stripped).strip()
    if not stripped:
        stripped = raw
    norm = unicodedata.normalize("NFKC", stripped).casefold()
    return _NORM_TITLE_NOISE_RE.sub(" ", norm).strip()


def _hit_sources_tuple(*hits: NetdiskHit) -> tuple[str, ...]:
    tags: list[str] = []
    for h in hits:
        for s in h.sources:
            if s:
                tags.append(s)
        own = h.source_name or h.source_id
        if own:
            tags.append(own)
    return tuple(dict.fromkeys(tags))


def _merge_same_url_hits(prev: NetdiskHit, cur: NetdiskHit) -> NetdiskHit:
    srcs = _hit_sources_tuple(prev, cur)
    prev_url = strip_code_fragment(prev.url)
    cur_url = strip_code_fragment(cur.url)
    url = prev_url
    if "#/list/share" in cur_url and "#/list/share" not in prev_url:
        url = cur_url
    title = prev.title
    if (not title or title == prev.url or title == prev_url) and cur.title and cur.title != cur.url:
        title = cur.title
    elif len(cur.title) > len(title) and len(title) < 16 and cur.title != cur.url:
        title = cur.title
    password = _resolve_hit_password(prev) or _resolve_hit_password(cur)
    date_text = (
        max(prev.date_text, cur.date_text)
        if (prev.date_text and cur.date_text)
        else (prev.date_text or cur.date_text)
    )
    updated_ts = max(prev.updated_ts or 0.0, cur.updated_ts or 0.0) or None
    size_bytes = prev.size_bytes if prev.size_bytes is not None else cur.size_bytes
    size_text = prev.size_text or cur.size_text
    formats = tuple(dict.fromkeys((*prev.formats, *cur.formats)))[:6]
    category = prev.category or cur.category
    if prev.verified_at > cur.verified_at and prev.validity != VALIDITY_UNKNOWN:
        validity, v_reason, v_at = prev.validity, prev.validity_reason, prev.verified_at
    elif cur.verified_at > prev.verified_at and cur.validity != VALIDITY_UNKNOWN:
        validity, v_reason, v_at = cur.validity, cur.validity_reason, cur.verified_at
    elif _VALIDITY_PREF_ORDER.get(cur.validity, 0) > _VALIDITY_PREF_ORDER.get(prev.validity, 0):
        validity, v_reason, v_at = cur.validity, cur.validity_reason, cur.verified_at
    else:
        validity = prev.validity
        v_reason = prev.validity_reason or cur.validity_reason
        v_at = max(prev.verified_at, cur.verified_at)
    tier = prev.availability_tier or cur.availability_tier
    return _dc_replace(
        prev,
        url=url,
        title=title,
        password=password,
        date_text=date_text,
        updated_ts=updated_ts,
        size_bytes=size_bytes,
        size_text=size_text,
        formats=formats,
        category=category,
        validity=validity,
        validity_reason=v_reason,
        verified_at=v_at,
        availability_tier=tier,
        sources=srcs,
    )


def _hit_quality_key(hit: NetdiskHit) -> tuple:
    return (
        _VALIDITY_QUALITY_ORDER.get(hit.validity, 1),
        _TIER_QUALITY_ORDER.get(hit.availability_tier, 1),
        1 if _resolve_hit_password(hit) else 0,
        1 if hit.size_bytes is not None else 0,
        hit.updated_ts or 0.0,
        len(hit.title or ""),
    )


def deduplicate_netdisk_hits(hits: Iterable[NetdiskHit]) -> list[NetdiskHit]:
    """Deduplicate normalized URL and (platform, normalized_title) pairs in O(N) across aggregated sources.

    Preserves all configured source provenance in ``hit.sources`` and keeps distinct platforms separate
    (cross-platform mirrors are grouped on demand via grouped view). Never transplants a passcode from
    one URL onto a different URL.
    """
    url_order: list[NetdiskHit] = []
    by_url: dict[str, int] = {}
    for raw_hit in hits or ():
        if not raw_hit.url:
            continue
        code = _resolve_hit_password(raw_hit)
        clean_url = strip_code_fragment(raw_hit.url)
        hit = (
            _dc_replace(raw_hit, url=clean_url, password=code)
            if (clean_url != raw_hit.url or code != (raw_hit.password or ""))
            else raw_hit
        )
        uk = normalize_netdisk_url(hit.url, hit.platform)
        if uk in by_url:
            idx = by_url[uk]
            url_order[idx] = _merge_same_url_hits(url_order[idx], hit)
        else:
            by_url[uk] = len(url_order)
            srcs = _hit_sources_tuple(hit)
            url_order.append(_dc_replace(hit, sources=srcs) if srcs != hit.sources else hit)

    out: list[NetdiskHit] = []
    by_plat_title: dict[tuple[str, str], int] = {}
    for hit in url_order:
        nt = normalize_netdisk_title(hit.title, url=hit.url)
        if len(nt.replace(" ", "")) < 4:
            out.append(hit)
            continue
        pt_key = (hit.platform, nt)
        if pt_key not in by_plat_title:
            by_plat_title[pt_key] = len(out)
            out.append(hit)
            continue
        idx = by_plat_title[pt_key]
        prev = out[idx]
        if _hit_quality_key(hit) > _hit_quality_key(prev):
            winner, loser = hit, prev
        else:
            winner, loser = prev, hit
        merged_sources = _hit_sources_tuple(winner, loser)
        out[idx] = _dc_replace(
            winner,
            sources=merged_sources,
            size_bytes=winner.size_bytes if winner.size_bytes is not None else loser.size_bytes,
            size_text=winner.size_text or loser.size_text,
            date_text=winner.date_text or loser.date_text,
            updated_ts=winner.updated_ts if winner.updated_ts is not None else loser.updated_ts,
            formats=tuple(dict.fromkeys((*winner.formats, *loser.formats)))[:6],
            category=winner.category or loser.category,
        )
    return out


def _retire_widget(w: QWidget | None) -> None:
    """Safely hide and schedule child widget deletion without reparenting to top-level window."""
    if w is None:
        return
    w.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
    w.hide()
    w.deleteLater()


def _resolve_hit_password(hit: NetdiskHit) -> str:
    return normalize_share_code(hit.password) or extract_share_code(hit.url, hit.title)


def build_hit_handoff_url(hit: NetdiskHit) -> str:
    """Return a clean share URL with #提取码 stripped and fragment-safe ?pwd= applied when present."""
    code = _resolve_hit_password(hit)
    clean_url = strip_code_fragment(hit.url)
    if code and hit.platform in ALL_NETDISK_FILTER_PLATFORMS:
        return apply_netdisk_code(clean_url, code)
    return clean_url


def _normalize_hit_for_handoff(hit: NetdiskHit) -> NetdiskHit:
    code = _resolve_hit_password(hit)
    handoff_url = build_hit_handoff_url(hit)
    if handoff_url == hit.url and code == (hit.password or ""):
        return hit
    return _dc_replace(hit, url=handoff_url, password=code)


def format_hit_copy_line(hit: NetdiskHit) -> str:
    """Format one clipboard/export line preserving fragment-safe ?pwd= and explicit 提取码 suffix."""
    norm = _normalize_hit_for_handoff(hit)
    if norm.password and norm.platform in ALL_NETDISK_FILTER_PLATFORMS:
        return f"{norm.url} 提取码: {norm.password}"
    return norm.url


def serialize_netdisk_hits(hits, fmt: str = "txt") -> str:
    """Serialize hits into txt / csv / json / thunder / markdown with hardened extraction-code propagation."""
    from ...core.netdisk_export import export_netdisk_hits

    items = [_normalize_hit_for_handoff(h) for h in (hits or ())]
    kind = str(fmt or "txt").strip().lower()
    if kind == "csv":
        buf = io.StringIO()
        writer = csv.writer(buf, lineterminator="\n")
        writer.writerow(["平台", "资源标题", "提取码", "链接", "来源", "时间", "大小", "状态"])
        for h in items:
            writer.writerow([
                h.platform_label,
                (h.title or "").replace("\r", " ").replace("\n", " ").strip(),
                h.password or "",
                h.url,
                h.channel or h.source_name or "",
                h.date_text or "",
                h.display_size,
                _VALIDITY_LABELS.get(h.validity, h.validity),
            ])
        return buf.getvalue()
    if kind == "json":
        payload = {
            "schema": _RESULTS_EXPORT_SCHEMA,
            "exported_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "count": len(items),
            "hits": [h.to_dict() for h in items],
        }
        return json.dumps(payload, ensure_ascii=False, indent=2)
    return export_netdisk_hits(items, fmt=kind)


def _validate_results_export_bytes(fmt: str):
    kind = str(fmt or "txt").strip().lower()

    def _validate(_tmp_path: Path, raw: bytes) -> None:
        text = raw.decode("utf-8")
        if not text.strip():
            raise ValueError("导出的结果清单为空")
        if kind == "json":
            data = json.loads(text)
            if not isinstance(data, dict) or not isinstance(data.get("hits"), list):
                raise ValueError("导出的 JSON 结构无效")
        elif kind == "csv":
            rows = list(csv.reader(io.StringIO(text)))
            if len(rows) < 2:
                raise ValueError("导出的 CSV 缺少数据行")
        elif kind == "markdown":
            if "|" not in text:
                raise ValueError("导出的 Markdown 表格结构无效")

    return _validate


class NetdiskSearchWidget(QWidget):
    """Multi-Netdisk Aggregation Search Workspace inside Discover Hub."""

    download_requested = Signal(object)       # tuple[NetdiskHit, ...]
    pick_files_requested = Signal(object)     # NetdiskHit
    open_in_sniff_requested = Signal(str)     # url (backwards-compat)
    open_in_sniff_with_code = Signal(str, str)  # url, password
    keyword_watch_added = Signal(str)         # keyword
    inspect_group_requested = Signal(object)  # NetdiskHitGroup -> SlideDrawer comparison
    proxy_requested = Signal()
    login_requested = Signal(str)             # platform_key
    status_message = Signal(str)
    cross_search_requested = Signal(str, str)  # keyword, discover_tab ("magnet"/"ebooks"/"music")
    results_updated = Signal(int)             # count of visible hits after filter/render
    search_status = Signal(str)
    stream_progress = Signal(int, int, int)   # done_sources, total_sources, found_hits
    precheck_finished = Signal(object)        # summary dict of share-link precheck counts
    _partial_hits_ready = Signal(int, object, object)
    _probe_item_ready = Signal(int, object)
    _precheck_item_ready = Signal(int, str, object)

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        store: NetdiskSourceStore | None = None,
        proxy_provider=None,
        sites_proxy_provider=None,
        fetcher=None,
        capability_provider=None,
        embedded_in_discover: bool = False,
    ):
        super().__init__(parent)
        self._store = store or NetdiskSourceStore()
        self._health = NetdiskSourceHealth(self._store._dir)
        self._circuit_breaker = NetdiskSourceCircuitBreaker(health=self._health)
        self._probe_cache = ShareProbeCache(self._store._dir)
        self._precheck_cache = ShareLinkPrecheckCache()
        self._precheck_statuses: dict[str, ShareLinkPrecheckResult] = {}
        self._sources: tuple[NetdiskSource, ...] = self._store.load()
        self._proxy_provider = proxy_provider
        self._sites_proxy_provider = sites_proxy_provider
        self._fetcher = fetcher
        self._capability_provider = capability_provider
        self._cached_capability: LocalNetdiskCapability | None = None
        self._embedded_in_discover = bool(embedded_in_discover)
        self._has_searched: bool = False
        self._all_hits: list[NetdiskHit] = []
        self._visible_hits: list[NetdiskHit] = []
        self._visible_groups: list[NetdiskHitGroup] = []
        self._selected_platform: str = "all"
        self._free_only: bool = False
        self._coded_only: bool = False
        self._ready_only: bool = False
        self._grouped_view: bool = False
        self._format_filter: str = "all"
        self._size_filter: str = "all"
        self._date_filter: str = "all"
        self._validity_filter: str = "hide_expired"
        self._cooled_skipped: int = 0
        self._search_started_at: float = 0.0
        self._search_seq: int = 0
        self._probe_seq: int = 0
        self._precheck_seq: int = 0
        self._active_total_sources: int = 0
        self._search_worker: FnWorker | None = None
        self._verify_worker: FnWorker | None = None
        self._auto_probe_worker: FnWorker | None = None
        self._precheck_worker: FnWorker | None = None
        self._platform_counts: dict[str, int] = {}
        self._tiered_cap: LocalNetdiskCapability | None = None
        self._closed = False
        self._partial_hits_ready.connect(self._on_partial_hits, Qt.QueuedConnection)
        self._probe_item_ready.connect(self._on_probe_item, Qt.QueuedConnection)
        self._precheck_item_ready.connect(self._on_precheck_item, Qt.QueuedConnection)

        lay = QVBoxLayout(self)
        if self._embedded_in_discover:
            lay.setContentsMargins(0, 6, 0, 6)
        else:
            lay.setContentsMargins(12, 10, 12, 10)
        lay.setSpacing(10)

        # Row 1: Elevated Search Bar (visually hidden when embedded inside DiscoverHubPage)
        self._search_bar = QWidget(self)
        self._search_bar.setObjectName("netdiskPrimarySearchBar")
        bar = QHBoxLayout(self._search_bar)
        bar.setContentsMargins(0, 0, 0, 0)
        bar.setSpacing(8)
        self.keyword = QLineEdit(self._search_bar)
        self.keyword.setFixedHeight(36)
        self.keyword.setAccessibleName("搜索网盘")
        self.keyword.addAction(studio_theme.icon("search", "subtle", 14), QLineEdit.LeadingPosition)
        self.keyword.returnPressed.connect(self.start_search)
        bar.addWidget(self.keyword, 1)

        self.search_btn = QPushButton("搜索网盘", self._search_bar)
        self.search_btn.setProperty("tier", "primary")
        self.search_btn.setFixedHeight(36)
        self.search_btn.setCursor(Qt.PointingHandCursor)
        self.search_btn.clicked.connect(self.start_search)
        bar.addWidget(self.search_btn)

        action_parent = self if self._embedded_in_discover else self._search_bar
        action_h = 28 if self._embedded_in_discover else 36

        self.cancel_btn = QPushButton("停止", action_parent)
        self.cancel_btn.setFixedHeight(action_h)
        if self._embedded_in_discover:
            self.cancel_btn.setIcon(studio_theme.icon("x", "err", 13))
            self.cancel_btn.setProperty("chrome", "tool")
            self.cancel_btn.setProperty("tier", "ghost")
        self.cancel_btn.setCursor(Qt.PointingHandCursor)
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.hide()
        self.cancel_btn.clicked.connect(self.cancel_search)

        self.watch_kw_btn = QPushButton("追更此词", action_parent)
        self.watch_kw_btn.setIcon(studio_theme.icon("star", "muted", 13))
        self.watch_kw_btn.setFixedHeight(action_h)
        if self._embedded_in_discover:
            self.watch_kw_btn.setProperty("chrome", "tool")
            self.watch_kw_btn.setProperty("tier", "ghost")
        self.watch_kw_btn.setCursor(Qt.PointingHandCursor)
        self.watch_kw_btn.setToolTip("新资源会在订阅中标红")
        self.watch_kw_btn.clicked.connect(self._add_keyword_watch)

        self.cross_btn = QPushButton("跨区联动", action_parent)
        self.cross_btn.setIcon(studio_theme.icon("external", "muted", 13))
        self.cross_btn.setProperty("chrome", "tool")
        self.cross_btn.setProperty("tier", "ghost")
        self.cross_btn.setFixedHeight(action_h)
        self.cross_btn.setCursor(Qt.PointingHandCursor)
        cross_menu = QMenu(self.cross_btn)
        cross_menu.addAction("用当前词搜磁力资源", lambda: self._emit_cross_search("magnet"))
        cross_menu.addAction("用当前词搜电子书", lambda: self._emit_cross_search("ebooks"))
        cross_menu.addAction("用当前词搜无损音乐", lambda: self._emit_cross_search("music"))
        self.cross_btn.setMenu(cross_menu)
        if not self._embedded_in_discover:
            self.cross_btn.hide()

        self.sources_btn = QPushButton("网盘源管理…", self._search_bar)
        self.sources_btn.clicked.connect(self.open_sources_dialog)
        if self._embedded_in_discover:
            self.sources_btn.hide()
            bar.addWidget(self.sources_btn)
            self._search_bar.hide()
        else:
            bar.addWidget(self.cancel_btn)
            bar.addWidget(self.watch_kw_btn)
            bar.addWidget(self.cross_btn)
            bar.addWidget(self.sources_btn)
        lay.addWidget(self._search_bar)

        # Row 1b: Recent Search History Chips (auto-hidden when empty)
        self._history_bar = QWidget(self)
        self._history_lay = QHBoxLayout(self._history_bar)
        self._history_lay.setContentsMargins(0, 0, 0, 0)
        self._history_lay.setSpacing(6)
        lay.addWidget(self._history_bar)
        self._refresh_history_chips()

        # Row 2: Crisp Provider Quick-Filter Pills (全部 / 夸克 / 阿里 / 百度 / 迅雷 / UC) + Distinct Ghost Tools
        plat_row = QHBoxLayout()
        plat_row.setContentsMargins(0, 0, 0, 0)
        plat_row.setSpacing(8)
        pills_host = QWidget(self)
        pills_host.setObjectName("netdiskQuickProviderBar")
        self._quick_provider_bar = pills_host
        pills_flow = FlowLayout(pills_host, margin=0, spacing=6)
        self._plat_base_labels: dict[str, str] = {
            **{k: lbl for k, lbl in QUICK_PROVIDER_PILLS},
            **{p: NETDISK_LABELS[p] for p in ALL_NETDISK_FILTER_PLATFORMS if p not in _QUICK_PROVIDER_KEYS},
        }
        self._plat_buttons: dict[str, QPushButton] = {}
        self.quick_provider_buttons: dict[str, QPushButton] = {}
        for key, label in QUICK_PROVIDER_PILLS:
            btn = QPushButton(label, pills_host)
            btn.setObjectName(f"netdiskQuickPill_{key}")
            btn.setProperty("pill", True)
            btn.setFixedHeight(26)
            btn.setCheckable(True)
            btn.setChecked(key == "all")
            btn.setCursor(Qt.PointingHandCursor)
            tip = "查看全部网盘结果" if key == "all" else f"仅看{NETDISK_LABELS.get(key, label)}结果"
            btn.setToolTip(tip)
            btn.clicked.connect(lambda _c=False, k=key: self._select_platform_filter(k))
            pills_flow.addWidget(btn)
            self._plat_buttons[key] = btn
            self.quick_provider_buttons[key] = btn
        plat_row.addWidget(pills_host, 1)

        row_div = QFrame(self)
        row_div.setObjectName("studioDialogDivider")
        row_div.setFixedWidth(1)
        row_div.setFixedHeight(18)
        plat_row.addWidget(row_div, 0, Qt.AlignTop)

        tools_lay = QHBoxLayout()
        tools_lay.setContentsMargins(0, 0, 0, 0)
        tools_lay.setSpacing(4)
        self.hide_expired_btn = QPushButton("隐藏已失效", self)
        self.hide_expired_btn.setObjectName("netdiskHideExpiredBtn")
        self.hide_expired_btn.setAccessibleName("隐藏已失效")
        self.hide_expired_btn.setProperty("pill", True)
        self.hide_expired_btn.setFixedHeight(26)
        self.hide_expired_btn.setCheckable(True)
        self.hide_expired_btn.setChecked(self._validity_filter == "hide_expired")
        self.hide_expired_btn.setCursor(Qt.PointingHandCursor)
        self.hide_expired_btn.setToolTip("隐藏已失效网盘分享链接")
        self.hide_expired_btn.toggled.connect(self._toggle_hide_expired)

        self.adv_filter_btn = QPushButton("高级筛选", self)
        self.adv_filter_btn.setIcon(studio_theme.icon("sliders", "muted", 13))
        self.adv_filter_btn.setProperty("chrome", "tool")
        self.adv_filter_btn.setProperty("tier", "ghost")
        self.adv_filter_btn.setFixedHeight(28)
        self.adv_filter_btn.setCheckable(True)
        self.adv_filter_btn.setCursor(Qt.PointingHandCursor)
        self.adv_filter_btn.setToolTip("展开或收起筛选")
        self.adv_filter_btn.toggled.connect(self._toggle_adv_filters)
        if self._embedded_in_discover:
            tools_lay.addWidget(self.cancel_btn)
            tools_lay.addWidget(self.watch_kw_btn)
            tools_lay.addWidget(self.cross_btn)
        tools_lay.addWidget(self.hide_expired_btn)
        tools_lay.addWidget(self.adv_filter_btn)
        plat_row.addLayout(tools_lay, 0)
        lay.addLayout(plat_row)

        # Collapsible Advanced Filter Drawer (cleanly hidden by default to maximize results area)
        adv_card = QFrame(self)
        adv_card.setObjectName("studioFilterDrawer")
        adv_lay = QVBoxLayout(adv_card)
        adv_lay.setContentsMargins(12, 10, 12, 10)
        adv_lay.setSpacing(8)

        toggles_row = QHBoxLayout()
        toggles_row.setSpacing(6)
        self.free_only_btn = QPushButton("仅免登", adv_card)
        self.free_only_btn.setProperty("tier", "subtle")
        self.free_only_btn.setFixedHeight(26)
        self.free_only_btn.setCheckable(True)
        self.free_only_btn.setCursor(Qt.PointingHandCursor)
        self.free_only_btn.setToolTip("仅蓝奏云和城通免登录下载")
        self.free_only_btn.toggled.connect(self._toggle_free_only)
        toggles_row.addWidget(self.free_only_btn)

        self.coded_only_btn = QPushButton("含提取码", adv_card)
        self.coded_only_btn.setProperty("tier", "subtle")
        self.coded_only_btn.setFixedHeight(26)
        self.coded_only_btn.setCheckable(True)
        self.coded_only_btn.setCursor(Qt.PointingHandCursor)
        self.coded_only_btn.setToolTip("仅显示已识别提取码的结果")
        self.coded_only_btn.toggled.connect(self._toggle_coded_only)
        toggles_row.addWidget(self.coded_only_btn)

        self.ready_only_btn = QPushButton("立即可下 (L1)", adv_card)
        self.ready_only_btn.setProperty("tier", "subtle")
        self.ready_only_btn.setFixedHeight(26)
        self.ready_only_btn.setCheckable(True)
        self.ready_only_btn.setCursor(Qt.PointingHandCursor)
        self.ready_only_btn.setToolTip("按已登录账号与剩余配额筛选可下载项")
        self.ready_only_btn.toggled.connect(self._toggle_ready_only)
        toggles_row.addWidget(self.ready_only_btn)

        self.grouped_view_btn = QPushButton("聚合视图", adv_card)
        self.grouped_view_btn.setProperty("tier", "subtle")
        self.grouped_view_btn.setFixedHeight(26)
        self.grouped_view_btn.setCheckable(True)
        self.grouped_view_btn.setCursor(Qt.PointingHandCursor)
        self.grouped_view_btn.setToolTip("合并同名镜像，免登录源优先")
        self.grouped_view_btn.toggled.connect(self._toggle_grouped_view)
        toggles_row.addWidget(self.grouped_view_btn)

        self.verify_btn = QPushButton("校验有效性", adv_card)
        self.verify_btn.setProperty("tier", "subtle")
        self.verify_btn.setFixedHeight(26)
        self.verify_btn.setCursor(Qt.PointingHandCursor)
        self.verify_btn.setToolTip("检测选中项或前 15 条链接")
        self.verify_btn.clicked.connect(self.verify_selected_or_top)
        toggles_row.addWidget(self.verify_btn)
        toggles_row.addStretch(1)

        self.reset_filters_btn = QPushButton("重置筛选", adv_card)
        self.reset_filters_btn.setProperty("chrome", "tool")
        self.reset_filters_btn.setProperty("tier", "ghost")
        self.reset_filters_btn.setFixedHeight(26)
        self.reset_filters_btn.setCursor(Qt.PointingHandCursor)
        self.reset_filters_btn.clicked.connect(self._reset_dim_filters)
        toggles_row.addWidget(self.reset_filters_btn)
        adv_lay.addLayout(toggles_row)

        dim_row = QHBoxLayout()
        dim_row.setSpacing(6)
        self.format_combo = QComboBox(adv_card)
        self.format_combo.setToolTip("按文件格式筛选")
        self.format_combo.addItem("格式：全部", "all")
        for fkey, flbl in FORMAT_CATEGORY_LABELS.items():
            self.format_combo.addItem(f"格式：{flbl}", fkey)
        for ext in ("mkv", "mp4", "pdf", "epub", "flac", "exe", "apk", "zip"):
            self.format_combo.addItem(f".{ext}", ext)
        self.format_combo.currentIndexChanged.connect(self._on_dim_filter_changed)
        dim_row.addWidget(self.format_combo)

        self.size_combo = QComboBox(adv_card)
        self.size_combo.setToolTip("按文件总大小筛选")
        for lbl, skey in (
            ("大小：不限", "all"),
            ("< 100 MB", "lt100m"),
            ("100 MB - 2 GB", "mid"),
            ("> 2 GB", "gt2g"),
            ("仅已知大小", "known"),
        ):
            self.size_combo.addItem(lbl, skey)
        self.size_combo.currentIndexChanged.connect(self._on_dim_filter_changed)
        dim_row.addWidget(self.size_combo)

        self.date_combo = QComboBox(adv_card)
        self.date_combo.setToolTip("按发布或更新时间筛选")
        for lbl, dkey in (
            ("时间：不限", "all"),
            ("近 7 天", "7"),
            ("近 30 天", "30"),
            ("近 1 年", "365"),
        ):
            self.date_combo.addItem(lbl, dkey)
        self.date_combo.currentIndexChanged.connect(self._on_dim_filter_changed)
        dim_row.addWidget(self.date_combo)

        self.validity_combo = QComboBox(adv_card)
        self.validity_combo.setToolTip("默认隐藏已取消或失效的分享")
        for lbl, vkey in (
            ("自动隐藏失效", "hide_expired"),
            ("状态：全部", "all"),
            ("仅确认有效", "valid_only"),
        ):
            self.validity_combo.addItem(lbl, vkey)
        self.validity_combo.currentIndexChanged.connect(self._on_dim_filter_changed)
        dim_row.addWidget(self.validity_combo)

        self.local_filter = QLineEdit(adv_card)
        self.local_filter.setAccessibleName("筛选标题、来源或格式")
        self.local_filter.addAction(studio_theme.icon("search", "subtle", 14), QLineEdit.LeadingPosition)
        self.local_filter.setClearButtonEnabled(True)
        self.local_filter.setMaximumWidth(220)
        self.local_filter.textChanged.connect(lambda _t="": (self._refresh_adv_filter_badge(), self._render_table()))
        dim_row.addWidget(self.local_filter, 1)
        adv_lay.addLayout(dim_row)

        extra_plat_row = QHBoxLayout()
        extra_plat_row.setContentsMargins(0, 0, 0, 0)
        extra_plat_row.setSpacing(6)
        extra_plat_lbl = QLabel("更多网盘", adv_card)
        extra_plat_lbl.setProperty("role", "muted")
        extra_plat_row.addWidget(extra_plat_lbl, 0, Qt.AlignTop)
        extra_host = QWidget(adv_card)
        extra_host.setObjectName("netdiskExtraProviderBar")
        extra_flow = FlowLayout(extra_host, margin=0, spacing=4)
        for pkey in ALL_NETDISK_FILTER_PLATFORMS:
            if pkey in _QUICK_PROVIDER_KEYS:
                continue
            plabel = NETDISK_LABELS[pkey]
            ebtn = QPushButton(plabel, extra_host)
            ebtn.setProperty("pill", True)
            ebtn.setFixedHeight(24)
            ebtn.setCheckable(True)
            ebtn.setChecked(False)
            ebtn.setCursor(Qt.PointingHandCursor)
            ebtn.setToolTip(f"仅看{plabel}结果")
            ebtn.clicked.connect(lambda _c=False, k=pkey: self._select_platform_filter(k))
            extra_flow.addWidget(ebtn)
            self._plat_buttons[pkey] = ebtn
        extra_plat_row.addWidget(extra_host, 1)
        adv_lay.addLayout(extra_plat_row)

        self.adv_filter_drawer = CollapsibleSection(adv_card, self, expanded=False)
        lay.addWidget(self.adv_filter_drawer)

        # Row 2c: Filtered Dead-Share Audit Bar (auto-hidden when empty)
        self._expired_bar = QWidget(self)
        exp_lay = QHBoxLayout(self._expired_bar)
        exp_lay.setContentsMargins(0, 0, 0, 0)
        exp_lay.setSpacing(8)
        self._expired_lbl = QLabel("", self._expired_bar)
        self._expired_lbl.setProperty("role", "muted")
        exp_lay.addWidget(self._expired_lbl, 1)
        self._view_expired_btn = QPushButton("查看/恢复已过滤…", self._expired_bar)
        self._view_expired_btn.setProperty("chrome", "tool")
        self._view_expired_btn.setProperty("tier", "ghost")
        self._view_expired_btn.setFixedHeight(26)
        self._view_expired_btn.setCursor(Qt.PointingHandCursor)
        self._view_expired_btn.clicked.connect(self._show_expired_audit_dialog)
        exp_lay.addWidget(self._view_expired_btn)
        self._expired_bar.hide()
        lay.addWidget(self._expired_bar)

        # Row 3: Stacked EmptyState + Shimmer Loading + Flat Results Table
        self.results_stack = FadeSlideStack(self)
        self.empty_state = EmptyState(
            "搜索网盘",
            "输入关键词开始搜索",
            icon_name="search",
            action_text="追更当前词",
            on_action=self._add_keyword_watch,
            secondary_text="管理网盘源",
            on_secondary=self.open_sources_dialog,
            parent=self.results_stack,
        )
        self.results_stack.addWidget(self.empty_state)
        self.loading_skeleton = ShimmerSkeleton(self.results_stack, rows=6, card_height=44)
        self.results_stack.addWidget(self.loading_skeleton)

        self.results_model = _PrecheckHitTableModel(self.results_stack)
        self.table = VirtualNetdiskTable(self.results_model, self.results_stack)
        self.table.setObjectName("netdiskFlatTable")
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(36)
        self.table.setAlternatingRowColors(True)
        self.table.setSortingEnabled(False)
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._show_context_menu)
        hh = self.table.horizontalHeader()
        hh.setSectionsClickable(True)
        hh.sectionClicked.connect(self._on_header_clicked)
        self._sort_col: int = -1
        self._sort_order = Qt.AscendingOrder
        hh.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(1, QHeaderView.Stretch)
        hh.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(3, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(4, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(5, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(6, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(7, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(8, QHeaderView.ResizeToContents)
        self.table.cellClicked.connect(self._on_cell_clicked)
        self.table.itemDoubleClicked.connect(lambda _it: self._download_selected())
        self.table.selectionModel().selectionChanged.connect(self._on_table_selection_changed)
        QShortcut(QKeySequence(Qt.Key_Delete), self.table, self._remove_selected_rows, context=Qt.WidgetShortcut)
        QShortcut(QKeySequence.SelectAll, self.table, self._select_all_rows, context=Qt.WidgetShortcut)
        self.results_stack.addWidget(self.table)
        self.results_stack.setCurrentWidget(self.empty_state)
        lay.addWidget(self.results_stack, 1)
        _bind_theme_changed(self, "apply_theme")

        # Row 4a: Contextual Floating Action Dock (appears cleanly when >=1 row selected)
        self.action_dock = FloatingActionDock(self)
        self.copy_btn = QPushButton("复制链接+码", self.action_dock)
        self.copy_btn.setProperty("tier", "ghost")
        self.copy_btn.setCursor(Qt.PointingHandCursor)
        self.copy_btn.clicked.connect(self._copy_selected)
        self.action_dock.add_widget(self.copy_btn)

        self.pick_btn = QPushButton("预览选文件…", self.action_dock)
        self.pick_btn.setCursor(Qt.PointingHandCursor)
        self.pick_btn.setToolTip("预览分享目录并选择文件")
        self.pick_btn.clicked.connect(self._pick_selected_files)
        self.action_dock.add_widget(self.pick_btn)

        self.sniff_btn = QPushButton("工坊打开", self.action_dock)
        self.sniff_btn.setCursor(Qt.PointingHandCursor)
        self.sniff_btn.setToolTip("打开分享，在网页点普通下载")
        self.sniff_btn.clicked.connect(self._open_selected_in_sniff)
        self.action_dock.add_widget(self.sniff_btn)

        self.remove_rows_btn = QPushButton("移除", self.action_dock)
        self.remove_rows_btn.setProperty("tier", "danger")
        self.remove_rows_btn.setCursor(Qt.PointingHandCursor)
        self.remove_rows_btn.setToolTip("从结果中移除（Del）")
        self.remove_rows_btn.clicked.connect(self._remove_selected_rows)
        self.action_dock.add_widget(self.remove_rows_btn)

        self.dl_btn = QPushButton("下载选中项", self.action_dock)
        self.dl_btn.setProperty("tier", "primary")
        self.dl_btn.setCursor(Qt.PointingHandCursor)
        self.dl_btn.clicked.connect(self._download_selected)
        self.action_dock.add_widget(self.dl_btn)
        lay.addWidget(self.action_dock)

        # Row 4b: Minimal Quiet Status Bar
        foot = QHBoxLayout()
        foot.setSpacing(8)
        self.status_lbl = QLabel(self._idle_summary(), self)
        self.status_lbl.setProperty("role", "muted")
        foot.addWidget(self.status_lbl, 1)

        self.select_all_btn = QPushButton("全选", self)
        self.select_all_btn.setProperty("tier", "ghost")
        self.select_all_btn.setCursor(Qt.PointingHandCursor)
        self.select_all_btn.clicked.connect(self._toggle_select_all_rows)
        foot.addWidget(self.select_all_btn)

        self.export_btn = QPushButton("导出清单…", self)
        self.export_btn.setProperty("tier", "ghost")
        self.export_btn.setCursor(Qt.PointingHandCursor)
        self.export_btn.setToolTip("导出选中项或全部结果")
        self.export_btn.clicked.connect(self._export_hits_dialog)
        foot.addWidget(self.export_btn)
        lay.addLayout(foot)
        self._sync_hide_expired_btn_style()

    def theme_contrast_pairs(self) -> dict[str, tuple[str, str]]:
        """Expose active foreground/background pairs for obsidian & alabaster WCAG AA verification."""
        surf_bg = studio_theme.token("surface")
        card2_bg = studio_theme.token("card2")
        accent_bg = studio_theme.token("accent")
        return {
            "hide_expired_on": (
                ensure_wcag_foreground(studio_theme.token("accent_fg"), accent_bg),
                accent_bg,
            ),
            "hide_expired_off": (
                ensure_wcag_foreground(studio_theme.token("text"), card2_bg),
                card2_bg,
            ),
            "status_valid": (
                _ensure_wcag_fg(studio_theme.token("ok")).name(),
                surf_bg,
            ),
            "status_valid_with_pwd": (
                _ensure_wcag_fg(studio_theme.token("accent")).name(),
                surf_bg,
            ),
            "status_expired": (
                _ensure_wcag_fg(studio_theme.token("err")).name(),
                surf_bg,
            ),
            "status_unknown": (
                _ensure_wcag_fg(studio_theme.token("muted")).name(),
                surf_bg,
            ),
        }

    def _sync_hide_expired_btn_style(self) -> None:
        if not hasattr(self, "hide_expired_btn"):
            return
        pairs = self.theme_contrast_pairs()
        on_fg, on_bg = pairs["hide_expired_on"]
        off_fg, off_bg = pairs["hide_expired_off"]
        border_col = studio_theme.token("border")
        border_strong = studio_theme.token("border_strong")
        hover_col = studio_theme.token("hover")
        accent_col = studio_theme.token("accent")
        self.hide_expired_btn.setStyleSheet(
            f"QPushButton#netdiskHideExpiredBtn {{ "
            f"background: {off_bg}; color: {off_fg}; border: 1px solid {border_col}; "
            f"border-radius: 13px; padding: 0 10px; font-weight: 500; }} "
            f"QPushButton#netdiskHideExpiredBtn:hover {{ background: {hover_col}; border-color: {border_strong}; }} "
            f"QPushButton#netdiskHideExpiredBtn:checked {{ "
            f"background: {on_bg}; color: {on_fg}; border: 1px solid {accent_col}; font-weight: 600; }}"
        )

    def _toggle_hide_expired(self, checked: bool) -> None:
        target = "hide_expired" if checked else "all"
        self._validity_filter = target
        if hasattr(self, "validity_combo"):
            idx = self.validity_combo.findData(target)
            if idx >= 0 and self.validity_combo.currentIndex() != idx:
                self.validity_combo.blockSignals(True)
                self.validity_combo.setCurrentIndex(idx)
                self.validity_combo.blockSignals(False)
        self._refresh_adv_filter_badge()
        self._render_table()

    def _toggle_adv_filters(self, checked: bool) -> None:
        self.adv_filter_drawer.set_expanded(bool(checked), animate=True)

    def _refresh_adv_filter_badge(self) -> None:
        if not hasattr(self, "adv_filter_btn"):
            return
        cnt = 0
        if self._free_only:
            cnt += 1
        if self._coded_only:
            cnt += 1
        if self._ready_only:
            cnt += 1
        if self._grouped_view:
            cnt += 1
        if self._format_filter != "all":
            cnt += 1
        if self._size_filter != "all":
            cnt += 1
        if self._date_filter != "all":
            cnt += 1
        if self._validity_filter != "hide_expired":
            cnt += 1
        if self._selected_platform not in _QUICK_PROVIDER_KEYS:
            cnt += 1
        if hasattr(self, "local_filter") and self.local_filter.text().strip():
            cnt += 1
        self.adv_filter_btn.setText(f"高级筛选 ({cnt})" if cnt else "高级筛选")

    def _idle_summary(self) -> str:
        enabled = sum(1 for s in self._sources if s.enabled)
        if enabled == 0:
            return "没有启用的搜索源，可在网盘源管理中启用"
        return f"已启用 {enabled}/{len(self._sources)} 个网盘搜索源"

    def _open_history_chip_menu(self, chip: QWidget, kw: str, pos) -> None:
        menu = QMenu(chip)
        menu.addAction("重新搜索").triggered.connect(
            lambda _c=False, k=kw: (self.keyword.setText(k), self.start_search())
        )
        menu.addAction("删除此条记录").triggered.connect(
            lambda _c=False, k=kw: self._remove_search_history_item(k)
        )
        menu.addSeparator()
        menu.addAction("清空历史").triggered.connect(lambda _c=False: self._clear_search_history())
        exec_and_cleanup_menu(menu, chip.mapToGlobal(pos))

    def _refresh_history_chips(self) -> None:
        while self._history_lay.count():
            it = self._history_lay.takeAt(0)
            w = it.widget()
            if w is not None:
                _retire_widget(w)
        hist = self._store.load_history()
        if not hist:
            self._history_bar.hide()
            return
        card_bg = studio_theme.token("card2")
        hover_bg = studio_theme.token("hover")
        border_col = studio_theme.token("border")
        border_strong = studio_theme.token("border_strong")
        text_col = _ensure_wcag_fg(studio_theme.token("text"), (card_bg, hover_bg)).name()
        muted_col = _ensure_wcag_fg(studio_theme.token("muted"), (card_bg, hover_bg)).name()
        del_col = _ensure_wcag_fg(studio_theme.token("muted"), (card_bg, border_col)).name()
        frame_qss = (
            f"QFrame#netdiskHistoryChip {{ "
            f"background: {card_bg}; border: 1px solid {border_col}; border-radius: 12px; }} "
            f"QFrame#netdiskHistoryChip:hover {{ "
            f"background: {hover_bg}; border-color: {border_strong}; }}"
        )
        pick_qss = (
            f"QPushButton#netdiskHistoryPickBtn {{ "
            f"background: transparent; border: none; color: {muted_col}; "
            f"font-size: 12px; padding: 0px 2px 0px 8px; }} "
            f"QPushButton#netdiskHistoryPickBtn:hover {{ color: {text_col}; }}"
        )
        del_qss = (
            f"QPushButton#netdiskHistoryDelBtn {{ "
            f"background: transparent; border: none; border-radius: 9px; "
            f"color: {del_col}; font-size: 12px; padding: 0px; }} "
            f"QPushButton#netdiskHistoryDelBtn:hover {{ "
            f"background: {border_col}; color: {text_col}; }}"
        )
        lbl = QLabel("最近搜过：", self._history_bar)
        lbl.setProperty("role", "muted")
        self._history_lay.addWidget(lbl)
        for kw in hist[:8]:
            chip = QFrame(self._history_bar)
            chip.setObjectName("netdiskHistoryChip")
            chip.setProperty("_history_query", kw)
            chip.setFixedHeight(24)
            chip.setStyleSheet(frame_qss)
            chip.setContextMenuPolicy(Qt.CustomContextMenu)
            chip.customContextMenuRequested.connect(
                lambda pos, w=chip, k=kw: self._open_history_chip_menu(w, k, pos)
            )
            clay = QHBoxLayout(chip)
            clay.setContentsMargins(0, 0, 3, 0)
            clay.setSpacing(1)

            disp = kw if len(kw) <= 18 else f"{kw[:17]}…"
            b = QPushButton(disp, chip)
            b.setObjectName("netdiskHistoryPickBtn")
            b.setProperty("_history_query", kw)
            b.setFlat(True)
            b.setAutoDefault(False)
            b.setFixedHeight(22)
            b.setCursor(Qt.PointingHandCursor)
            b.setToolTip("点击重新搜索")
            b.setStyleSheet(pick_qss)
            b.clicked.connect(lambda _c=False, k=kw: (self.keyword.setText(k), self.start_search()))
            clay.addWidget(b)

            del_btn = QPushButton("×", chip)
            del_btn.setObjectName("netdiskHistoryDelBtn")
            del_btn.setProperty("_history_query", kw)
            del_btn.setFlat(True)
            del_btn.setAutoDefault(False)
            del_btn.setFixedSize(18, 18)
            del_btn.setCursor(Qt.PointingHandCursor)
            del_btn.setToolTip("删除此条记录")
            del_btn.setAccessibleName(f"删除 {kw}")
            del_btn.setStyleSheet(del_qss)
            del_btn.clicked.connect(lambda _c=False, k=kw: self._remove_search_history_item(k))
            clay.addWidget(del_btn)

            self._history_lay.addWidget(chip)
        self._history_lay.addStretch(1)
        clr_hist = QPushButton("清空历史", self._history_bar)
        clr_hist.setProperty("tier", "ghost")
        clr_hist.setCursor(Qt.PointingHandCursor)
        clr_hist.setToolTip("清空网盘搜索历史")
        clr_hist.clicked.connect(self._clear_search_history)
        self._history_lay.addWidget(clr_hist)
        self._history_bar.show()

    def _remove_search_history_item(self, kw: str) -> None:
        self._store.remove_history(kw)
        try:
            shared_search_history_store().remove("discover", kw)
        except (OSError, RuntimeError, ValueError) as exc:
            _log.debug("netdisk: failed to remove shared history %r: %s", kw, exc)
        self._refresh_history_chips()

    def _clear_search_history(self) -> None:
        self._store.clear_history()
        try:
            shared_search_history_store().clear("discover")
        except (OSError, RuntimeError, ValueError) as exc:
            _log.debug("netdisk: failed to clear shared history: %s", exc)
        self._refresh_history_chips()
        self.status_message.emit("已清空网盘搜索历史")

    def _select_all_rows(self) -> None:
        if self.table.rowCount() > 0:
            self.table.selectAll()

    def _toggle_select_all_rows(self) -> None:
        rc = self.table.rowCount()
        if rc <= 0:
            return
        sel_rows = self.table.selectionModel().selectedRows() if self.table.selectionModel() else []
        if len(sel_rows) >= rc:
            self.table.clearSelection()
        else:
            self.table.selectAll()

    def _on_table_selection_changed(self) -> None:
        rc = self.table.rowCount()
        n = len(self.table.selectionModel().selectedRows()) if self.table.selectionModel() else 0
        if hasattr(self, "select_all_btn"):
            self.select_all_btn.setText("取消全选" if rc > 0 and n >= rc else "全选")
        if hasattr(self, "dl_btn"):
            self.dl_btn.setText(f"下载选中项 ({n})" if n else "下载选中项")
        if hasattr(self, "action_dock"):
            self.action_dock.set_count_text(f"已选 {n} 条资源", visible=(n > 0))

    def _remove_selected_rows(self) -> None:
        sel = self.selected_hits()
        if not sel:
            self.status_message.emit("选择要移除的结果")
            return
        if self._grouped_view:
            rows = sorted({idx.row() for idx in self.table.selectionModel().selectedRows()}) if self.table.selectionModel() else []
            drop_keys: set[str] = set()
            for r in rows:
                it = self.table.item(r, 0)
                grp = it.data(Qt.UserRole + 1) if it is not None else None
                if isinstance(grp, NetdiskHitGroup):
                    drop_keys.update(h.key for h in grp.hits)
            if not drop_keys:
                drop_keys = {h.key for h in sel}
        else:
            drop_keys = {h.key for h in sel}
        before = len(self._all_hits)
        self._all_hits = [h for h in self._all_hits if h.key not in drop_keys]
        removed = before - len(self._all_hits)
        self._render_table()
        self._on_table_selection_changed()
        self.status_message.emit(f"已从当前列表移除 {removed} 条搜索结果")

    def _clear_all_rows(self) -> None:
        if not self._all_hits:
            return
        self._all_hits = []
        self._render_table()
        self._on_table_selection_changed()
        self.status_message.emit("已清空当前网盘搜索结果")

    def _toggle_free_only(self, checked: bool) -> None:
        self._free_only = bool(checked)
        self._refresh_adv_filter_badge()
        self._render_table()

    def _toggle_coded_only(self, checked: bool) -> None:
        self._coded_only = bool(checked)
        self._refresh_adv_filter_badge()
        self._render_table()

    def _toggle_ready_only(self, checked: bool) -> None:
        self._ready_only = bool(checked)
        self._refresh_adv_filter_badge()
        self._render_table()

    def _local_capability(self) -> LocalNetdiskCapability:
        if callable(self._capability_provider):
            try:
                cap = self._capability_provider()
                if isinstance(cap, LocalNetdiskCapability):
                    return cap
            except Exception as exc:
                _log.debug("netdisk: capability_provider failed: %s", exc)
        if self._cached_capability is not None:
            return self._cached_capability
        return detect_local_capability(query_baidu_quota=False)

    def _prepare_ranked_hits(self, hits) -> list[NetdiskHit]:
        deduped = deduplicate_netdisk_hits(hits)
        cap = self._local_capability()
        tiered = apply_availability_tiers(deduped, cap)
        self._tiered_cap = cap
        ranked = list(rank_netdisk_hits(tiered, source_scores=self._health.source_scores(), capability=cap))
        val_order = {VALIDITY_VALID: 0, VALIDITY_UNKNOWN: 1, VALIDITY_CHALLENGE: 2, VALIDITY_EXPIRED: 3}
        tier_order = {"L1": 0, "L2": 1, "L3": 2, "": 2, "L4": 4}
        ranked.sort(
            key=lambda h: (
                0 if (h.validity == VALIDITY_VALID and bool(h.password)) else 1,
                val_order.get(h.validity, 1),
                0 if (h.availability_tier != "L4" and (bool(h.password) or h.platform in LOGIN_FREE_PLATFORMS)) else 1,
                tier_order.get(h.availability_tier, 2),
            )
        )
        return ranked

    def set_hits(self, hits: Iterable[NetdiskHit]) -> list[NetdiskHit]:
        """Deduplicate, rank, and render an aggregated batch of netdisk hits."""
        self._all_hits = self._prepare_ranked_hits(hits)
        self._render_table()
        return list(self._all_hits)

    def provider_hit_counts(self) -> dict[str, int]:
        """Return live per-provider hit counts for the active non-platform filter set."""
        return dict(self._platform_counts)

    def _toggle_grouped_view(self, checked: bool) -> None:
        self._grouped_view = bool(checked)
        self._refresh_adv_filter_badge()
        self._render_table()

    def _select_platform_filter(self, key: str) -> None:
        self._selected_platform = key if key in self._plat_buttons else "all"
        for k, b in self._plat_buttons.items():
            b.setChecked(k == self._selected_platform)
        self._refresh_adv_filter_badge()
        self._render_table()

    def _active_proxy(self) -> str | None:
        if callable(self._sites_proxy_provider):
            try:
                p = self._sites_proxy_provider()
                if p:
                    return str(p)
            except Exception as exc:
                _log.debug("netdisk: sites_proxy_provider failed: %s", exc)
        return None

    def open_sources_dialog(self) -> None:
        dlg = NetdiskSourcesDialog(self._store, self, circuit_breaker=self._circuit_breaker)
        if dlg.exec() == QDialog.Accepted:
            self._sources = self._store.load()
            self.status_lbl.setText(self._idle_summary())
            self.status_message.emit("已更新网盘搜索源配置")
        dlg.deleteLater()

    def start_search(self) -> None:
        kw = self.keyword.text().strip()
        if not kw:
            self.status_lbl.setText("请输入要检索的关键词")
            return
        import time as _time

        self.cancel_search()
        self._sources = self._store.load()
        filtered_sources, cooled_n = self._health.filter_active(self._sources)
        self._cooled_skipped = cooled_n
        enabled = [s for s in filtered_sources if s.enabled]
        self._all_hits = []
        self._render_table()
        if not enabled:
            if cooled_n > 0:
                self.status_lbl.setText("搜索源均在 30 分钟冷却期，可在网盘源管理中清除冷却或换源")
            else:
                self.status_lbl.setText("没有启用的搜索源，可在网盘源管理中添加或启用")
            self.search_status.emit('failed')
            return

        try:
            self._store.record_history(kw)
            if should_record_query(kw):
                shared_search_history_store().record("discover", kw)
            self._refresh_history_chips()
        except (OSError, RuntimeError, ValueError) as exc:
            _log.debug("netdisk: failed to record search history for %r: %s", kw, exc)

        targets = ALL_SEARCH_PLATFORMS if self._selected_platform == "all" else (self._selected_platform,)
        proxy = self._active_proxy()
        self._search_seq += 1
        seq = self._search_seq
        self._has_searched = True
        self._active_total_sources = len(enabled)
        self._search_started_at = _time.monotonic()
        self.search_btn.setEnabled(False)
        self.cancel_btn.setEnabled(True)
        self.cancel_btn.show()
        self.status_lbl.setText(f"正在搜索「{kw}」（{len(enabled)} 个来源）")
        if not self._all_hits:
            self.empty_state.set_content(
                f"正在并发检索「{kw}」…",
                f"{len(enabled)} 个国内免代理源正在加速响应，快源命中后将立即流式展示。",
                icon_name="sparkles",
            )
            if hasattr(self, "loading_skeleton"):
                self.results_stack.setCurrentWidget(self.loading_skeleton)

        scores_map = self._health.source_scores()
        sources_snap = tuple(
            s
            for _idx, s in sorted(
                enumerate(filtered_sources),
                key=lambda pair: (-round(float(scores_map.get(pair[1].id, 0.0)), 2), pair[0]),
            )
        )
        provider = self._proxy_provider
        fetcher = self._fetcher

        def _on_partial(partial_hits, partial_states):
            if not self._closed:
                self._partial_hits_ready.emit(seq, partial_hits, partial_states)

        cb = self._circuit_breaker

        def _work(stop):
            return search_netdisk_sources(
                sources_snap,
                kw,
                platforms=targets,
                proxy=proxy,
                proxy_provider=provider,
                stop=stop,
                fetcher=fetcher,
                on_partial=_on_partial,
                circuit_breaker=cb,
                explicit_retry=(len(enabled) == 1),
            )

        w = FnWorker(_work, abandon=True)
        self._search_worker = w
        QObject.connect(
            w,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda res, err, wk=w: self._on_search_done(wk, res, err),
            Qt.QueuedConnection,
        )
        self.search_status.emit('searching')
        w.start()

    def _apply_cached_probes(self, hits) -> list[NetdiskHit]:
        out: list[NetdiskHit] = []
        for h in hits or ():
            cached = self._probe_cache.get(h.key)
            if cached is not None:
                out.append(cached.apply_to_hit(h))
            else:
                out.append(h)
        return out

    def _on_partial_hits(self, seq: int, hits, states) -> None:
        if self._closed or seq != self._search_seq or self._search_worker is None:
            return
        enriched = self._apply_cached_probes(hits)
        ranked = self._prepare_ranked_hits(enriched)
        self._all_hits = ranked
        done_n = len(states or {})
        total_n = max(done_n, self._active_total_sources)
        if ranked:
            self._render_table()
            shown_n = len(self._visible_hits)
            self.status_lbl.setText(f"已响应 {done_n}/{total_n} 源 · 找到 {len(ranked)} 条")
            self.stream_progress.emit(done_n, total_n, shown_n)
            self.search_status.emit("partial")
        else:
            self.status_lbl.setText(f"已响应 {done_n}/{total_n} 源 · 找到 0 条")
            self.stream_progress.emit(done_n, total_n, 0)

    def _cancel_share_precheck(self) -> None:
        self._precheck_seq += 1
        if self._precheck_worker is not None:
            wk, self._precheck_worker = self._precheck_worker, None
            disconnect_all(wk.done)
            try:
                wk.cancel()
            except (RuntimeError, AttributeError) as exc:
                _log.debug("netdisk: precheck_worker cancel skipped: %s", exc)
            release(wk)

    def _cancel_auto_probe(self) -> None:
        self._probe_seq += 1
        if self._auto_probe_worker is not None:
            wk, self._auto_probe_worker = self._auto_probe_worker, None
            disconnect_all(wk.done)
            try:
                wk.cancel()
            except (RuntimeError, AttributeError) as exc:
                _log.debug("netdisk: auto_probe_worker cancel skipped: %s", exc)
            release(wk)

    def cancel_search(self) -> None:
        self._search_seq += 1
        self._cancel_auto_probe()
        self._cancel_share_precheck()
        if self._search_worker is not None:
            wk, self._search_worker = self._search_worker, None
            disconnect_all(wk.done)
            try:
                wk.cancel()
            except (RuntimeError, AttributeError) as exc:
                _log.debug("netdisk: search_worker cancel skipped: %s", exc)
            release(wk)
            self.search_status.emit('cancelled')
        self.search_btn.setEnabled(True)
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.hide()

    def _on_search_done(self, worker: FnWorker, res, err) -> None:
        is_current = worker is self._search_worker
        if is_current:
            self._search_worker = None
        disconnect_all(worker.done)
        release(worker)
        if self._closed or not is_current:
            return
        self.search_btn.setEnabled(True)
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.hide()
        if err:
            self.status_lbl.setText(f"网盘检索出错：{err}")
            self.search_status.emit('failed')
            return
        import time as _time

        hits, states = res or ((), {})
        elapsed_ms = max(1, int((_time.monotonic() - self._search_started_at) * 1000)) if self._search_started_at else 0
        for sid, st in (states or {}).items():
            if st.get("state") == "ok":
                self._health.record_ok(sid, elapsed_ms)
            elif st.get("state") == "error":
                self._health.record_error(sid, str(st.get("error") or ""))
        enriched = self._apply_cached_probes(hits)
        self._all_hits = self._prepare_ranked_hits(enriched)
        self._render_table()
        ok_cnt = sum(1 for st in states.values() if st.get("state") == "ok")
        skip_proxy = sum(1 for st in states.values() if st.get("state") == "needs_proxy")
        open_cb_cnt = sum(1 for st in states.values() if st.get("state") == "open_circuit")
        err_cnt = sum(1 for st in states.values() if st.get("state") == "error")
        free_cnt = sum(1 for h in self._all_hits if h.platform in LOGIN_FREE_PLATFORMS)
        total_cnt = max(len(states), self._active_total_sources)
        responded_cnt = ok_cnt + err_cnt
        parts = [
            f"已响应 {responded_cnt}/{total_cnt} 源 · 找到 {len(self._all_hits)} 条",
            f"共找到 {len(self._all_hits)} 条去重结果",
            f"{ok_cnt} 个源成功",
        ]
        if free_cnt:
            parts.append(f"含 {free_cnt} 条免登直下")
        if self._cooled_skipped or open_cb_cnt:
            parts.append(f"{self._cooled_skipped + open_cb_cnt} 个故障源熔断跳过")
        if skip_proxy:
            parts.append(f"{skip_proxy} 个需代理源已自动跳过")
        if err_cnt:
            parts.append(f"{err_cnt} 个源暂不可达")
        self.status_lbl.setText(" · ".join(parts))
        if not ok_cnt and not self._all_hits:
            self.search_status.emit('failed')
        else:
            self.search_status.emit('partial' if err_cnt or skip_proxy or self._cooled_skipped or open_cb_cnt else 'ready')
        if self._fetcher is None and os.environ.get("OG_DISABLE_AUTO_PROBE") != "1":
            self.start_background_precheck(self._all_hits[:16])

    def _build_filter_options(self, *, include_platform: bool = True) -> NetdiskFilterOptions:
        sz = str(self._size_filter or "all")
        min_b: int | None = None
        max_b: int | None = None
        inc_unk_sz = True
        if sz == "lt100m":
            max_b, inc_unk_sz = 100 * 1024 * 1024, False
        elif sz == "mid":
            min_b, max_b, inc_unk_sz = 100 * 1024 * 1024, 2 * 1024 * 1024 * 1024, False
        elif sz == "gt2g":
            min_b, inc_unk_sz = 2 * 1024 * 1024 * 1024, False
        elif sz == "known":
            inc_unk_sz = False

        dt = str(self._date_filter or "all")
        age_days = int(dt) if dt.isdigit() else None
        inc_unk_dt = age_days is None

        vf = str(self._validity_filter or "all")
        hide_exp = vf == "hide_expired"
        allowed_val = (VALIDITY_VALID,) if vf == "valid_only" else ()

        sort_by = {
            0: "platform",
            1: "title",
            2: "password",
            3: "source",
            4: "date",
            5: "validity",
            6: "size",
            7: "format",
            8: "tier",
        }.get(self._sort_col, "smart")

        return NetdiskFilterOptions(
            platform=self._selected_platform if include_platform else "all",
            login_free_only=self._free_only,
            coded_only=self._coded_only,
            ready_only=self._ready_only,
            hide_expired=hide_exp,
            allowed_validity=allowed_val,
            format_filter="" if self._format_filter == "all" else self._format_filter,
            min_size_bytes=min_b,
            max_size_bytes=max_b,
            include_unknown_size=inc_unk_sz,
            max_age_days=age_days,
            include_unknown_date=inc_unk_dt,
            text_query=self.local_filter.text().strip() if hasattr(self, "local_filter") else "",
            sort_by=sort_by,
            descending=(self._sort_order == Qt.DescendingOrder),
        )

    def _on_dim_filter_changed(self, _idx: int = 0) -> None:
        self._format_filter = str(self.format_combo.currentData() or "all")
        self._size_filter = str(self.size_combo.currentData() or "all")
        self._date_filter = str(self.date_combo.currentData() or "all")
        self._validity_filter = str(self.validity_combo.currentData() or "all")
        if hasattr(self, "hide_expired_btn"):
            want_checked = self._validity_filter == "hide_expired"
            if self.hide_expired_btn.isChecked() != want_checked:
                self.hide_expired_btn.blockSignals(True)
                self.hide_expired_btn.setChecked(want_checked)
                self.hide_expired_btn.blockSignals(False)
        self._refresh_adv_filter_badge()
        self._render_table()

    def _reset_dim_filters(self) -> None:
        for cb in (self.format_combo, self.size_combo, self.date_combo, self.validity_combo):
            cb.blockSignals(True)
            cb.setCurrentIndex(0)
            cb.blockSignals(False)
        self.local_filter.blockSignals(True)
        self.local_filter.clear()
        self.local_filter.blockSignals(False)
        self._format_filter = "all"
        self._size_filter = "all"
        self._date_filter = "all"
        self._validity_filter = "hide_expired"
        if hasattr(self, "hide_expired_btn"):
            self.hide_expired_btn.blockSignals(True)
            self.hide_expired_btn.setChecked(True)
            self.hide_expired_btn.blockSignals(False)
        if self._selected_platform not in _QUICK_PROVIDER_KEYS:
            self._selected_platform = "all"
            for k, b in self._plat_buttons.items():
                b.setChecked(k == "all")
        self._sort_col = -1
        self._refresh_adv_filter_badge()
        self._render_table()

    def _update_expired_bar(self) -> None:
        dead_hits = [h for h in self._all_hits if h.validity == VALIDITY_EXPIRED or h.availability_tier == "L4"]
        if hasattr(self, "hide_expired_btn"):
            self.hide_expired_btn.setText(f"隐藏已失效 ({len(dead_hits)})" if dead_hits else "隐藏已失效")
        if not hasattr(self, "_expired_bar"):
            return
        probing = self._auto_probe_worker is not None or self._precheck_worker is not None
        if not dead_hits and not probing:
            self._expired_bar.hide()
            return
        parts: list[str] = []
        if probing:
            parts.append("正在后台探测前排分享可用性并补全文件格式/大小…")
        if dead_hits:
            if self._validity_filter == "hide_expired":
                parts.append(f"已自动排除 {len(dead_hits)} 条已取消/失效或广告分享")
            else:
                parts.append(f"当前共检测到 {len(dead_hits)} 条已取消/失效或广告分享")
        self._expired_lbl.setText(" · ".join(parts))
        self._view_expired_btn.setVisible(bool(dead_hits))
        self._expired_bar.show()

    def _update_platform_counts(self, base_rows: list[NetdiskHit] | tuple[NetdiskHit, ...] | None = None) -> dict[str, int]:
        if base_rows is None:
            base_rows = filter_and_sort_netdisk_hits(
                self._all_hits,
                self._build_filter_options(include_platform=False),
            )
        counts: dict[str, int] = {"all": len(base_rows)}
        for h in base_rows:
            counts[h.platform] = counts.get(h.platform, 0) + 1
        self._platform_counts = counts
        for key, btn in self._plat_buttons.items():
            base = self._plat_base_labels.get(key, key)
            c = counts.get(key, 0)
            btn.setText(f"{base} ({c})" if c > 0 else base)
        return counts

    def _copy_hit_passcode(self, hit: NetdiskHit) -> str:
        """Extract any share passcode (pwd), copy it to clipboard, and emit a gentle confirmation."""
        code = _resolve_hit_password(hit)
        if not code:
            return ""
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(code)
        msg = f"已复制提取码 {code}"
        if hasattr(self, "status_lbl"):
            self.status_lbl.setText(msg)
        self.status_message.emit(msg)
        return code

    def _on_cell_clicked(self, row: int, col: int) -> None:
        it0 = self.table.item(row, 0)
        if it0 is None:
            return
        hit = it0.data(Qt.UserRole)
        grp = it0.data(Qt.UserRole + 1)
        if col == 2 and isinstance(hit, NetdiskHit):
            self._copy_hit_passcode(hit)
        elif col == 3 and self._grouped_view and isinstance(grp, NetdiskHitGroup) and len(grp.hits) > 1:
            self.inspect_group_requested.emit(grp)

    def _render_table(self) -> None:
        if self._all_hits:
            cap = self._local_capability()
            if self._tiered_cap != cap or any(not h.availability_tier for h in self._all_hits):
                self._all_hits = list(apply_availability_tiers(self._all_hits, cap))
                self._tiered_cap = cap
        base_rows = list(filter_and_sort_netdisk_hits(self._all_hits, self._build_filter_options(include_platform=False)))
        self._update_platform_counts(base_rows)
        self._update_expired_bar()
        if self._selected_platform == "all":
            rows = base_rows
        else:
            sel_plat = self._selected_platform
            rows = [h for h in base_rows if h.platform == sel_plat]
        self._visible_hits = rows
        self._visible_groups = list(group_netdisk_hits(rows)) if self._grouped_view else []

        if not rows:
            self.results_model.clear()
            if self._has_searched:
                kw = self.keyword.text().strip()
                if self._all_hits:
                    self.empty_state.set_content(
                        "当前筛选条件下无匹配结果",
                        "结果已被筛选隐藏，可重置筛选或查看全部网盘",
                        icon_name="layers",
                    )
                else:
                    self.empty_state.set_content(
                        f"暂未找到「{kw or '该词'}」的网盘资源",
                        "可缩短关键词、订阅新结果或启用更多搜索源",
                        icon_name="search",
                    )
            self.results_stack.setCurrentWidget(self.empty_state)
            self.results_updated.emit(0)
            return

        self.results_stack.setCurrentWidget(self.table)
        if hasattr(self.results_model, "set_precheck_map"):
            self.results_model.set_precheck_map(self._precheck_statuses)
        self.results_model.set_entries(self._visible_hits, self._visible_groups, grouped=self._grouped_view)
        self.results_updated.emit(len(rows))

    def _on_header_clicked(self, col: int) -> None:
        if self._sort_col == col:
            self._sort_order = Qt.DescendingOrder if self._sort_order == Qt.AscendingOrder else Qt.AscendingOrder
        else:
            self._sort_col = col
            self._sort_order = Qt.DescendingOrder if col in (4, 6) else Qt.AscendingOrder
        hh = self.table.horizontalHeader()
        hh.setSortIndicatorShown(True)
        hh.setSortIndicator(col, self._sort_order)
        self._render_table()

    def selected_hits(self) -> tuple[NetdiskHit, ...]:
        rows = sorted({idx.row() for idx in self.table.selectionModel().selectedRows()}) if self.table.selectionModel() else []
        out: list[NetdiskHit] = []
        for r in rows:
            it = self.table.item(r, 0)
            hit = it.data(Qt.UserRole) if it is not None else None
            if isinstance(hit, NetdiskHit):
                out.append(hit)
            elif 0 <= r < len(self._visible_hits):
                out.append(self._visible_hits[r])
        return tuple(out)

    def _download_selected(self) -> None:
        sel = self.selected_hits()
        if not sel:
            self.status_message.emit("选择至少一条网盘结果")
            return
        normalized = tuple(_normalize_hit_for_handoff(h) for h in sel)
        self.download_requested.emit(normalized)

    def _pick_selected_files(self) -> None:
        sel = self.selected_hits()
        if not sel:
            self.status_message.emit("选择一条分享以预览文件")
            return
        hit = _normalize_hit_for_handoff(sel[0])
        if hit.platform == "bt":
            self.status_message.emit("磁力链接请直接加入 BT 下载或复制")
            return
        self.pick_files_requested.emit(hit)

    def _copy_selected(self) -> None:
        sel = self.selected_hits()
        if not sel:
            self.status_message.emit("选择要复制的结果")
            return
        text = "\n".join(format_hit_copy_line(h) for h in sel)
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(text)
        has_codes = any(_resolve_hit_password(h) for h in sel)
        suffix = "（含提取码）" if has_codes else ""
        self.status_message.emit(f"已复制 {len(sel)} 条网盘链接{suffix}到剪贴板")

    def open_share_link(self, hit: NetdiskHit) -> NetdiskHit:
        """Open a netdisk share link, automatically copying any extracted passcode with gentle confirmation."""
        norm = _normalize_hit_for_handoff(hit)
        if norm.password:
            self._copy_hit_passcode(norm)
        self.open_in_sniff_with_code.emit(norm.url, norm.password)
        self.open_in_sniff_requested.emit(norm.url)
        return norm

    def _open_selected_in_sniff(self) -> None:
        sel = self.selected_hits()
        if not sel:
            self.status_message.emit("选择要在内置浏览器中打开的结果")
            return
        self.open_share_link(sel[0])

    def _handoff_selected_thunder(self, *, copy_only: bool = False) -> None:
        sel = self.selected_hits()
        if not sel:
            self.status_message.emit("选择一条资源")
            return
        first = sel[0]
        try:
            uri = encode_thunder_uri(first.url)
        except ValueError as exc:
            self.status_message.emit(str(exc))
            return
        if copy_only:
            cb = QApplication.clipboard()
            if cb is not None:
                cb.setText(uri)
            self.status_message.emit("已复制 thunder:// 迅雷专用链接到剪贴板")
            return
        err = open_in_thunder(first.url)
        if not err and _resolve_hit_password(first):
            self._copy_hit_passcode(first)
        else:
            self.status_message.emit(err or "已交给系统迅雷客户端打开")

    def _emit_cross_search(self, target_tab: str) -> None:
        kw = self.keyword.text().strip()
        if not kw:
            self.status_message.emit("输入关键词以搜索其他分区")
            return
        self.cross_search_requested.emit(kw, target_tab)

    def _add_keyword_watch(self) -> None:
        kw = self.keyword.text().strip()
        if not kw:
            self.status_message.emit("输入要订阅的关键词")
            return
        from ...core.keyword_watch import KeywordWatchStore

        store = KeywordWatchStore(self._store._dir)
        plats = ALL_NETDISK_FILTER_PLATFORMS if self._selected_platform == "all" else (self._selected_platform,)
        opts = self._build_filter_options(include_platform=False)
        _w, created = store.add_keyword(
            kw,
            platforms=plats,
            initial_hits=self._all_hits,
            format_filter=opts.format_filter,
            min_size_bytes=opts.min_size_bytes or 0,
            max_size_bytes=opts.max_size_bytes or 0,
            max_age_days=opts.max_age_days or 0,
            exclude_expired=True,
        )
        if created:
            self.status_message.emit(f"已将「{kw}」加入网盘关键词追更（可在「订阅追更」查看与检查更新）")
            self.keyword_watch_added.emit(kw)
        else:
            self.status_message.emit(f"「{kw}」已在网盘关键词追更列表中")

    def export_hits_to_file(
        self,
        dest_path: Path | str,
        *,
        fmt: str = "txt",
        hits=None,
        protected_paths=(),
    ) -> Path:
        """Atomically export netdisk hits (txt/csv/json/thunder/markdown) with fsync, validation & (st_dev, st_ino) guard."""
        targets = list(hits) if hits is not None else (list(self.selected_hits()) or list(self._visible_hits))
        if not targets:
            raise ValueError("当前没有可导出的搜索结果")
        content = serialize_netdisk_hits(targets, fmt=fmt)
        protected = (self._store.path, self._health.path, *tuple(protected_paths or ()))
        return atomic_write_validated_text(
            dest_path,
            content,
            encoding="utf-8",
            validator=_validate_results_export_bytes(fmt),
            protected_paths=protected,
        )

    def _export_hits_dialog(self) -> None:
        targets = list(self.selected_hits()) or list(self._visible_hits)
        if not targets:
            self.status_message.emit("当前没有可导出的搜索结果")
            return
        fn, selected_filter = QFileDialog.getSaveFileName(
            self,
            "导出网盘搜索结果清单",
            "netdisk_results.txt",
            "文本链接 (*.txt);;CSV 表格 (*.csv);;JSON 数据 (*.json);;迅雷批量链接 (*.thunder.txt);;Markdown 表格 (*.md)",
        )
        if not fn:
            return
        sf_low = (selected_filter or "").lower()
        fn_low = fn.lower()
        fmt = "txt"
        if "thunder" in sf_low or fn_low.endswith(".thunder.txt"):
            fmt = "thunder"
        elif "csv" in sf_low or fn_low.endswith(".csv"):
            fmt = "csv"
        elif "json" in sf_low or fn_low.endswith(".json"):
            fmt = "json"
        elif "markdown" in sf_low or fn_low.endswith(".md"):
            fmt = "markdown"
        try:
            self.export_hits_to_file(fn, fmt=fmt, hits=targets)
            self.status_message.emit(f"已导出 {len(targets)} 条网盘资源清单到：{fn}")
        except Exception as exc:
            msg = format_write_error(exc)
            self.status_lbl.setText(msg)
            self.status_message.emit(msg)
            studio_alert(self, "导出失败", msg, level="error")

    def _show_context_menu(self, pos) -> None:
        sel = self.selected_hits()
        if not sel:
            return
        menu = QMenu(self)
        menu.addAction("下载选中项", self._download_selected)
        if sel[0].platform != "bt":
            menu.addAction("预览选文件（省空间）…", self._pick_selected_files)
        menu.addAction("在内置工坊打开（免 VIP 接管）", self._open_selected_in_sniff)
        if sel[0].validity == VALIDITY_EXPIRED or sel[0].availability_tier == "L4":
            alt = select_fallback_mirror(sel[0], self._all_hits)
            if alt is not None:
                menu.addAction(
                    f"已改用有效镜像（{alt.platform_label}）",
                    lambda _c=False, a=alt: self.download_requested.emit((a,)),
                )

        # In grouped view, expose every mirror inside the collapsed group for direct pick/download
        rows = sorted({idx.row() for idx in self.table.selectionModel().selectedRows()}) if self.table.selectionModel() else []
        if self._grouped_view and rows:
            it0 = self.table.item(rows[0], 0)
            grp = it0.data(Qt.UserRole + 1) if it0 is not None else None
            if isinstance(grp, NetdiskHitGroup) and len(grp.hits) > 1:
                menu.addAction(
                    f"在右侧抽屉对比同组镜像（{len(grp.hits)} 链）",
                    lambda _c=False, g=grp: self.inspect_group_requested.emit(g),
                )
                sub = menu.addMenu(f"切换同组网盘镜像（共 {len(grp.hits)} 链）")
                for mirror in grp.hits:
                    star = "★ " if mirror.platform in LOGIN_FREE_PLATFORMS else ""
                    pwd_s = f" · 码:{mirror.password}" if mirror.password else ""
                    lbl = f"{star}{mirror.platform_label}{pwd_s}  [{mirror.source_name}]"
                    sub.addAction(lbl, lambda _c=False, h=mirror: self.download_requested.emit((h,)))

        menu.addSeparator()
        menu.addAction("复制链接 + 提取码", self._copy_selected)
        menu.addAction("交给系统迅雷打开", lambda: self._handoff_selected_thunder(copy_only=False))
        menu.addAction("复制 thunder:// 迅雷链", lambda: self._handoff_selected_thunder(copy_only=True))
        menu.addAction("导出选中结果清单…", self._export_hits_dialog)
        menu.addSeparator()
        menu.addAction("全选当前列表 (Ctrl+A)", self._select_all_rows)
        menu.addAction(f"从列表移除所选 ({len(sel)}) (Del)", self._remove_selected_rows)
        menu.addAction("清空当前搜索结果", self._clear_all_rows)
        exec_and_cleanup_menu(menu, self.table.viewport().mapToGlobal(pos))

    def precheck_status_for(self, hit_or_key: NetdiskHit | str) -> ShareLinkPrecheckResult | None:
        """Return the latest share-link precheck verdict for a hit or hit key."""
        key = hit_or_key.key if isinstance(hit_or_key, NetdiskHit) else str(hit_or_key or "")
        return self._precheck_statuses.get(key)

    def precheck_summary(self) -> dict[str, int]:
        """Count precheck verdicts across currently loaded hits."""
        counts = {
            SHARE_LINK_STATUS_VALID: 0,
            SHARE_LINK_STATUS_VALID_WITH_PWD: 0,
            SHARE_LINK_STATUS_EXPIRED: 0,
            SHARE_LINK_STATUS_UNKNOWN: 0,
        }
        for h in self._all_hits:
            pre = self._precheck_statuses.get(h.key)
            if pre is not None and pre.status in counts:
                counts[pre.status] += 1
        return counts

    def _apply_precheck_result_to_hit(self, hit: NetdiskHit, res: ShareLinkPrecheckResult) -> NetdiskHit:
        if res.status == SHARE_LINK_STATUS_EXPIRED:
            return hit.with_validity(
                VALIDITY_EXPIRED,
                reason=res.reason or "分享已失效",
                verified_at=res.checked_at,
                tier="L4",
            )
        if res.status in (SHARE_LINK_STATUS_VALID, SHARE_LINK_STATUS_VALID_WITH_PWD):
            return hit.with_validity(
                VALIDITY_VALID,
                reason=res.reason or SHARE_LINK_STATUS_LABELS[res.status],
                verified_at=res.checked_at,
            )
        return hit.with_validity(
            VALIDITY_UNKNOWN,
            reason=res.reason or "待验",
            verified_at=res.checked_at,
        )

    def apply_share_link_precheck(self, hit_key: str, result: ShareLinkPrecheckResult) -> bool:
        """Record one share-link precheck verdict and refresh the filtered results table."""
        if not hit_key or not isinstance(result, ShareLinkPrecheckResult):
            return False
        self._precheck_statuses[hit_key] = result
        changed = False
        updated: list[NetdiskHit] = []
        for h in self._all_hits:
            if h.key == hit_key:
                updated.append(self._apply_precheck_result_to_hit(h, result))
                changed = True
            else:
                updated.append(h)
        if changed:
            self._all_hits = updated
            self._render_table()
        return changed

    def start_background_precheck(
        self,
        targets: Iterable[NetdiskHit] | None = None,
        *,
        max_items: int = 20,
        fetcher=None,
        use_cache: bool = True,
        dns_resolver=None,
        polite_interval_s: float | None = None,
    ) -> bool:
        """Run bounded, polite, LRU-cached background share-link prechecks via FnWorker."""
        self._cancel_share_precheck()
        pool_items = list(targets) if targets is not None else list(self._all_hits)
        todo = [h for h in pool_items if h.url and h.platform != "bt"][: max(1, int(max_items))]
        if not todo:
            return False
        self._precheck_seq += 1
        seq = self._precheck_seq
        proxy = self._active_proxy()
        active_fetcher = fetcher if fetcher is not None else self._fetcher
        cache = self._precheck_cache

        def _work(stop):
            return probe_share_links_batch(
                todo,
                max_items=len(todo),
                max_workers=4,
                proxy=proxy,
                cache=cache,
                use_cache=use_cache,
                stop=stop,
                fetcher=active_fetcher,
                dns_resolver=dns_resolver,
                polite_interval_s=polite_interval_s,
                on_result=lambda k, r: (not self._closed) and self._precheck_item_ready.emit(seq, k, r),
            )

        w = FnWorker(_work, abandon=True)
        self._precheck_worker = w
        QObject.connect(
            w,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda res, err, wk=w, s=seq: self._on_share_precheck_done(wk, s, res, err),
            Qt.QueuedConnection,
        )
        w.start()
        self._update_expired_bar()
        return True

    def _on_precheck_item(self, seq: int, hit_key: str, res) -> None:
        if self._closed or seq != self._precheck_seq or not isinstance(res, ShareLinkPrecheckResult):
            return
        self.apply_share_link_precheck(hit_key, res)

    def _on_share_precheck_done(self, worker: FnWorker, seq: int, res, err) -> None:
        is_current = worker is self._precheck_worker
        if is_current:
            self._precheck_worker = None
        disconnect_all(worker.done)
        release(worker)
        if self._closed or not is_current or seq != self._precheck_seq:
            return
        if err:
            _log.debug("netdisk: background share precheck failed: %s", err)
            self._update_expired_bar()
            return
        if isinstance(res, dict) and res:
            for k, verdict in res.items():
                if isinstance(verdict, ShareLinkPrecheckResult):
                    self._precheck_statuses[k] = verdict
            self._all_hits = [
                self._apply_precheck_result_to_hit(h, res[h.key]) if h.key in res else h
                for h in self._all_hits
            ]
            self._health.record_probe_results(h for h in self._all_hits if h.key in res)
            self._all_hits = self._prepare_ranked_hits(self._all_hits)
        self._render_table()
        self.precheck_finished.emit(self.precheck_summary())

    def _start_auto_probe(self, targets: list[NetdiskHit]) -> None:
        self._cancel_auto_probe()
        todo = [h for h in targets if h.platform != "bt" and h.validity == VALIDITY_UNKNOWN][:12]
        if not todo:
            return
        self._probe_seq += 1
        seq = self._probe_seq
        proxy = self._active_proxy()
        fetcher = self._fetcher
        cache = self._probe_cache

        def _work(stop):
            return probe_netdisk_batch(
                todo,
                proxy=proxy,
                cache=cache,
                stop=stop,
                fetcher=fetcher,
                enable_engine_probe=(fetcher is None),
                on_result=lambda r: (not self._closed) and self._probe_item_ready.emit(seq, r),
            )

        w = FnWorker(_work, abandon=True)
        self._auto_probe_worker = w
        QObject.connect(
            w,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda res, err, wk=w, s=seq: self._on_auto_probe_done(wk, s, res, err),
            Qt.QueuedConnection,
        )
        w.start()
        self._update_expired_bar()

    def _on_probe_item(self, seq: int, res) -> None:
        if self._closed or seq != self._probe_seq or not isinstance(res, ShareProbeResult):
            return
        changed = False
        updated: list[NetdiskHit] = []
        for h in self._all_hits:
            if h.key == res.key:
                updated.append(res.apply_to_hit(h))
                changed = True
            else:
                updated.append(h)
        if changed:
            self._all_hits = updated
            self._render_table()

    def _on_auto_probe_done(self, worker: FnWorker, seq: int, res, _err) -> None:
        is_current = worker is self._auto_probe_worker
        if is_current:
            self._auto_probe_worker = None
        disconnect_all(worker.done)
        release(worker)
        if self._closed or not is_current or seq != self._probe_seq:
            return
        if self._fetcher is None:
            try:
                self._cached_capability = detect_local_capability(query_baidu_quota=True)
            except Exception as exc:
                _log.debug("netdisk: local capability refresh failed after auto-probe: %s", exc)
        if isinstance(res, dict) and res:
            self._all_hits = [res[h.key].apply_to_hit(h) if h.key in res else h for h in self._all_hits]
            self._health.record_probe_results(h for h in self._all_hits if h.key in res)
            self._all_hits = self._prepare_ranked_hits(self._all_hits)
        self._render_table()

    def _show_expired_audit_dialog(self) -> None:
        dead = [h for h in self._all_hits if h.validity == VALIDITY_EXPIRED or h.availability_tier == "L4"]
        if not dead:
            self.status_message.emit("当前没有被自动过滤的失效分享")
            return
        dlg = QDialog(self)
        title = f"已自动过滤的失效 / 广告分享（{len(dead)} 条）"
        dlg.setWindowTitle(title)
        dlg.resize(780, 420)
        lay = QVBoxLayout(dlg)
        polish_studio_dialog(
            dlg,
            lay,
            title,
            "已过滤取消、失效或疑似广告的分享，勾选记录可恢复显示",
            margins=(18, 16, 18, 16),
            spacing=10,
        )
        tbl = QTableWidget(len(dead), 4, dlg)
        tbl.setHorizontalHeaderLabels(["平台", "资源标题", "过滤原因", "链接"])
        tbl.setSelectionBehavior(QAbstractItemView.SelectRows)
        tbl.setSelectionMode(QAbstractItemView.ExtendedSelection)
        tbl.setEditTriggers(QAbstractItemView.NoEditTriggers)
        tbl.setAlternatingRowColors(False)
        tbl.setProperty("chromeless", True)
        tbl.verticalHeader().setVisible(False)
        tbl.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        tbl.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        tbl.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeToContents)
        tbl.horizontalHeader().setSectionResizeMode(3, QHeaderView.Stretch)
        for r, h in enumerate(dead):
            it0 = QTableWidgetItem(h.platform_label)
            it0.setData(Qt.UserRole, h.key)
            tbl.setItem(r, 0, it0)
            tbl.setItem(r, 1, QTableWidgetItem(h.title))
            tbl.setItem(r, 2, QTableWidgetItem(h.validity_reason or "分享已取消或失效"))
            tbl.setItem(r, 3, QTableWidgetItem(h.url))
        lay.addWidget(tbl, 1)

        btns = QHBoxLayout()
        btns.setSpacing(8)
        restore_sel_btn = QPushButton("恢复显示所选", dlg)
        restore_all_btn = QPushButton("全部恢复显示", dlg)
        restore_all_btn.setProperty("tier", "subtle")
        restore_all_btn.setCursor(Qt.PointingHandCursor)
        close_btn = QPushButton("关闭", dlg)
        style_dialog_buttons(primary=(restore_sel_btn,), ghost=(close_btn,))

        def _restore(keys: set[str]) -> None:
            if not keys:
                return
            for k in keys:
                self._precheck_statuses.pop(k, None)
            self._all_hits = [
                h.with_validity(VALIDITY_UNKNOWN, reason="用户手动保留", tier="L3") if h.key in keys else h
                for h in self._all_hits
            ]
            self._render_table()
            dlg.accept()

        restore_sel_btn.clicked.connect(
            lambda: _restore({tbl.item(i.row(), 0).data(Qt.UserRole) for i in tbl.selectionModel().selectedRows()})
        )
        restore_all_btn.clicked.connect(lambda: _restore({h.key for h in dead}))
        close_btn.clicked.connect(dlg.reject)
        btns.addWidget(restore_sel_btn)
        btns.addWidget(restore_all_btn)
        btns.addStretch(1)
        btns.addWidget(close_btn)
        lay.addLayout(btns)
        dlg.exec()
        dlg.deleteLater()

    def verify_selected_or_top(self) -> None:
        if self._verify_worker is not None:
            self.status_message.emit("已有链接有效性校验正在后台运行…")
            return
        targets = list(self.selected_hits())
        if not targets:
            targets = self._visible_hits[:15]
        if not targets:
            self.status_message.emit("当前没有可校验的结果")
            return
        proxy = self._active_proxy()
        fetcher = self._fetcher
        cache = self._probe_cache
        self.verify_btn.setEnabled(False)
        self.status_lbl.setText(f"正在校验 {len(targets)} 条分享并读取文件信息")

        def _work(stop):
            return probe_netdisk_batch(
                targets,
                proxy=proxy,
                cache=cache,
                stop=stop,
                fetcher=fetcher,
                enable_engine_probe=(fetcher is None),
            )

        w = FnWorker(_work, abandon=True)
        self._verify_worker = w
        QObject.connect(
            w,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda res, err, wk=w: self._on_verify_done(wk, res, err),
            Qt.QueuedConnection,
        )
        w.start()

    def _on_verify_done(self, worker: FnWorker, res, err) -> None:
        if worker is self._verify_worker:
            self._verify_worker = None
        disconnect_all(worker.done)
        release(worker)
        if self._closed:
            return
        self.verify_btn.setEnabled(True)
        if err or not isinstance(res, dict):
            self.status_lbl.setText(f"有效性校验失败：{err}")
            return
        if self._fetcher is None:
            try:
                self._cached_capability = detect_local_capability(query_baidu_quota=True)
            except Exception as exc:
                _log.debug("netdisk: local capability refresh failed after verify: %s", exc)
        self._all_hits = [res[h.key].apply_to_hit(h) if h.key in res else h for h in self._all_hits]
        self._health.record_probe_results([h for h in self._all_hits if h.key in res])
        self._all_hits = self._prepare_ranked_hits(self._all_hits)
        self._render_table()
        valid_n = sum(1 for v in res.values() if v.validity == VALIDITY_VALID)
        expired_n = sum(1 for v in res.values() if v.validity == VALIDITY_EXPIRED)
        self.status_lbl.setText(
            f"校验完成：{valid_n} 条在线可用，{expired_n} 条已失效并已隐藏，其余未确认或需提取码/验证"
        )

    def apply_theme(self, _name: str = "") -> None:
        if self._closed:
            return
        try:
            if hasattr(self, "cancel_btn") and self._embedded_in_discover:
                self.cancel_btn.setIcon(studio_theme.icon("x", "err", 13))
            if hasattr(self, "watch_kw_btn"):
                self.watch_kw_btn.setIcon(studio_theme.icon("star", "muted", 13))
            if hasattr(self, "cross_btn"):
                self.cross_btn.setIcon(studio_theme.icon("external", "muted", 13))
            if hasattr(self, "adv_filter_btn"):
                self.adv_filter_btn.setIcon(studio_theme.icon("sliders", "muted", 13))
            self._sync_hide_expired_btn_style()
            if hasattr(self, "_history_bar"):
                self._refresh_history_chips()
            if self._all_hits:
                self._render_table()
        except RuntimeError as exc:
            _log.debug("netdisk: apply_theme skipped on deleted widget: %s", exc)

    def _on_theme_changed(self, _name: str = "") -> None:
        self.apply_theme(_name)

    def shutdown(self) -> None:
        self._closed = True
        unbind = getattr(self, "_unbind_theme", None)
        if callable(unbind):
            try:
                unbind()
            except Exception as exc:
                _log.debug("netdisk: theme unbind failed on shutdown: %s", exc)
        else:
            try:
                studio_theme.theme_changed.disconnect(self._on_theme_changed)
            except (RuntimeError, TypeError) as exc:
                _log.debug("netdisk: theme_changed disconnect skipped: %s", exc)
        self.cancel_search()
        if self._verify_worker is not None:
            wk, self._verify_worker = self._verify_worker, None
            disconnect_all(wk.done)
            try:
                wk.cancel()
            except (RuntimeError, AttributeError) as exc:
                _log.debug("netdisk: verify_worker cancel skipped on shutdown: %s", exc)
            release(wk)
