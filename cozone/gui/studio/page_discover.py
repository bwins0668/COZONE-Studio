"""Unified Discover Hub: Magnet Resource Search + Netdisk + Music + Ebook Discovery."""
from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
import re
import threading
import uuid

import shiboken6
from PySide6.QtCore import QEvent, Qt, QTimer, Signal
from PySide6.QtGui import QFont, QFontMetrics
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ...core import bt_policy
from ...core.aggregation_models import CatalogItem, DownloadOption
from ...core.cnhifi_direct_bridge import (
    CnHifiDirectMasterBridge,
    CnHifiMasterEntry,
    parse_master_spec_from_title,
)
from ...core.collection_admission import create_collection_spec
from ...core.models import TaskOptions
from ...core.search_history_store import shared_search_history_store, should_record_query
from ...core import settings as _settings
from .discover_admission import (
    AdmissionReceipt,
    AdmissionResults,
    AdmissionRow,
    aggregate_receipts,
    build_host_admission_receipt,
    ensure_wcag_foreground,
    receipt_from_magnet_summary,
)
from .motion import FadeSlideStack, ShimmerSkeleton, bind_frame_clock, motion_enabled
from .search_history_bar import SearchHistoryBar
from .theme import studio_theme
from .widgets import PillSegment, StudioCard, StudioPageHeader, _bind_theme_changed

# Failure-message markers that indicate a proxy/network problem worth a contextual CTA.
_PROXY_HINT_MARKERS = (
    "proxy",
    "代理",
    "timeout",
    "超时",
    "connect",
    "连接",
    "network",
    "网络",
    "不可达",
    "dns",
    "403",
    "clash",
    "ssl",
)

_TAB_ORDER: tuple[str, ...] = ("magnet", "netdisk", "music", "ebooks")

_IDLE_GUIDANCE: dict[str, str] = {
    "magnet": "输入关键词搜磁力资源，或点击管理源配置资源库。",
    "netdisk": "输入关键词搜网盘分享，支持免登筛选与有效性校验。",
    "music": "输入歌名或歌手搜无损与母带音源，或开启私人 HiFi 雷达。",
    "ebooks": "输入书名、作者或 ISBN 搜公版书源，支持格式优先。",
}

_CNHIFI_LANE_TIMEOUT_S: float = 1.2
_QUALITY_BADGE_ROLE: int = int(Qt.UserRole) + 42
_QUALITY_TIER_ROLE: int = int(Qt.UserRole) + 43
_SOURCE_TEXT_ROLE: int = int(Qt.UserRole) + 44
_QUALITY_TIER_ORDER: tuple[str, ...] = ("dsd", "master", "hires", "flac")
_QUALITY_TIER_DISPLAY: dict[str, str] = {
    "dsd": "DSD",
    "master": "Master",
    "hires": "Hi-Res",
    "flac": "FLAC",
}
_MASTER_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:master|mqa|母带|臻品母带|原盘)(?![A-Za-z0-9])",
    re.I,
)
_LOSSLESS_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:flac|wav|ape|alac|aiff|wavpack|wv|tta|tak|lossless|sq|无损)(?![A-Za-z0-9])",
    re.I,
)
_QUERY_SPLIT_RE = re.compile(r"[\s\-_/·・,，.。()（）\[\]【】《》]+")
_CODEC_BADGE_MAP: dict[str, str] = {
    "flac": "FLAC",
    "wav": "WAV",
    "ape": "APE",
    "alac": "ALAC",
    "aiff": "AIFF",
    "wavpack": "WV",
    "tta": "TTA",
    "tak": "TAK",
}


@dataclass(frozen=True)
class MusicQualityBadge:
    """Classified HiFi quality badge for a returned music search result."""

    tier: str  # "dsd" | "master" | "hires" | "flac"
    label: str
    detail: str
    rank: int
    verified_master: bool = False


def _is_cnhifi_catalog_item(item: CatalogItem) -> bool:
    if str(getattr(item, "provider_id", "") or "").lower() == "cnhifi_music":
        return True
    for ev in getattr(item, "evidence", ()) or ():
        if isinstance(ev, str) and "cnhifi" in ev.lower():
            return True
    return False


def classify_music_quality_badge(item: CatalogItem | CnHifiMasterEntry) -> MusicQualityBadge | None:
    """Classify a music ``CatalogItem`` or ``CnHifiMasterEntry`` into DSD / Master / Hi-Res / FLAC."""
    if isinstance(item, CnHifiMasterEntry):
        item = item.to_catalog_item()
    if not isinstance(item, CatalogItem):
        return None

    is_cnhifi = _is_cnhifi_catalog_item(item)
    formats_text = " ".join(str(f).strip() for f in (item.formats or ()) if str(f).strip())
    ev_parts: list[str] = []
    for ev in item.evidence or ():
        if not isinstance(ev, str):
            continue
        if ev.startswith(("cnhifi:spec:", "quality:", "format:")):
            ev_parts.append(ev.split(":", 2)[-1].strip())
        elif "master" in ev.lower() or "hires" in ev.lower() or "dsd" in ev.lower() or "flac" in ev.lower():
            ev_parts.append(ev.strip())
    combined = " ".join(
        part
        for part in (formats_text, " ".join(ev_parts), item.description, item.title, item.album)
        if str(part or "").strip()
    )
    if not combined:
        return None

    spec = parse_master_spec_from_title(combined)
    has_master_word = bool(_MASTER_TOKEN_RE.search(combined))
    has_lossless_word = bool(_LOSSLESS_TOKEN_RE.search(combined))

    if bool(spec["is_dsd"]):
        dsd_lbl = str(spec["dsd_rate_label"] or "DSD").strip() or "DSD"
        detail = str(spec["format_badge"] or dsd_lbl).strip()
        return MusicQualityBadge(
            tier="dsd",
            label=dsd_lbl,
            detail=detail,
            rank=4,
            verified_master=bool(is_cnhifi or spec["is_sacd"] or has_master_word),
        )

    is_master = bool(
        (is_cnhifi and (spec["is_hires"] or spec["is_lossless"] or has_master_word or has_lossless_word))
        or (has_master_word and (spec["is_hires"] or spec["is_lossless"] or has_lossless_word))
    )
    if is_master:
        detail = str(spec["format_badge"] or formats_text or "24bit Master").strip()
        return MusicQualityBadge(
            tier="master",
            label="Master",
            detail=detail,
            rank=3,
            verified_master=True,
        )

    if bool(spec["is_hires"]):
        detail = str(spec["format_badge"] or "Hi-Res").strip()
        return MusicQualityBadge(
            tier="hires",
            label="Hi-Res",
            detail=detail,
            rank=2,
            verified_master=False,
        )

    if bool(spec["is_lossless"]) or has_lossless_word:
        codec = str(spec["codec"] or "").strip().lower()
        lbl = _CODEC_BADGE_MAP.get(codec, "FLAC")
        detail = str(spec["format_badge"] or lbl).strip()
        return MusicQualityBadge(
            tier="flac",
            label=lbl,
            detail=detail,
            rank=1,
            verified_master=False,
        )

    return None


def _music_relevance_bucket(item: CatalogItem, keyword: str) -> int:
    clean_kw = str(keyword or "").strip().casefold()
    if not clean_kw:
        return 1
    hay = " ".join(
        p for p in (item.title, " ".join(item.creators or ()), item.album) if p
    ).casefold()
    if clean_kw in hay:
        return 2
    terms = [t for t in _QUERY_SPLIT_RE.split(clean_kw) if t]
    if terms:
        hits = sum(1 for t in terms if t in hay)
        if hits == len(terms):
            return 2
        if hits > 0:
            return 1
    if "cnhifi:direct_master_bridge" in (item.evidence or ()):
        return 1
    return 0


def rank_music_catalog_items(
    items: Iterable[CatalogItem],
    *,
    keyword: str = "",
) -> list[CatalogItem]:
    """Deduplicate and rank music items so verified DSD / Master / Hi-Res / FLAC outrank standard results."""
    deduped: list[CatalogItem] = []
    index_by_key: dict[tuple[str, str], int] = {}
    for raw in items:
        if not isinstance(raw, CatalogItem) or raw.kind != "music" or raw.redacted:
            continue
        k = (raw.provider_id, raw.item_id)
        if k in index_by_key:
            pos = index_by_key[k]
            prev = deduped[pos]
            prev_badge = classify_music_quality_badge(prev)
            cur_badge = classify_music_quality_badge(raw)
            prev_rank = prev_badge.rank if prev_badge is not None else 0
            cur_rank = cur_badge.rank if cur_badge is not None else 0
            if cur_rank > prev_rank or (cur_rank == prev_rank and len(raw.formats) > len(prev.formats)):
                deduped[pos] = raw
            continue
        index_by_key[k] = len(deduped)
        deduped.append(raw)

    scored: list[tuple[int, int, int, int, CatalogItem]] = []
    for idx, item in enumerate(deduped):
        badge = classify_music_quality_badge(item)
        tier_rank = badge.rank if badge is not None else 0
        cnhifi_boost = 1 if _is_cnhifi_catalog_item(item) else 0
        rel_bucket = _music_relevance_bucket(item, keyword)
        scored.append((-rel_bucket, -tier_rank, -cnhifi_boost, idx, item))
    scored.sort(key=lambda row: row[:4])
    return [row[4] for row in scored]


def _measure_font_height(font: QFont, sample: str = "无损母带HiFiAgqy96k/24b") -> int:
    fm = QFontMetrics(font)
    return max(int(fm.height()), int(fm.boundingRect(sample).height()))


def _clamp_tooltip_20(text: str) -> str:
    clean = " ".join(str(text or "").split())
    if len(re.sub(r"\s+", "", clean)) <= 20:
        return clean
    out: list[str] = []
    non_ws = 0
    for ch in clean:
        if not ch.isspace():
            if non_ws >= 19:
                out.append("…")
                break
            non_ws += 1
        out.append(ch)
    return "".join(out).rstrip()


class _SafeSearchHistoryBar(SearchHistoryBar):
    """SearchHistoryBar subclass retiring old chips via hide + WA_DontShowOnScreen without top-level detachment."""

    def _clear_layout(self) -> None:
        while self._lay.count():
            it = self._lay.takeAt(0)
            w = it.widget()
            if w is not None:
                w.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
                w.hide()
                w.deleteLater()


@dataclass
class SearchCancelToken:
    """Generation-scoped cancellation token for a single Discover tab search."""

    generation: int
    tab: str
    keyword: str
    cancelled: bool = False

    def cancel(self) -> None:
        self.cancelled = True

    @property
    def active(self) -> bool:
        return not self.cancelled


class DiscoverHubPage(QWidget):
    """Unified Discover Center integrating Resource Search, Netdisk Search, Music, and Ebooks."""

    submitted = Signal()
    locate_task_requested = Signal(str)
    open_bt_settings = Signal()
    open_network_settings = Signal()
    open_accounts_requested = Signal(str)
    open_in_sniff_requested = Signal(str)
    open_in_sniff_with_code = Signal(str, str)
    inspect_requested = Signal(str, object)  # title, QWidget -> SlideDrawer
    music_state_changed = Signal()
    music_search_requested = Signal(str)
    open_music_radar_requested = Signal()
    _cnhifi_lane_ready = Signal(int, str, object)

    def __init__(self, host_obj, parent: QWidget | None = None, *, cnhifi_bridge=None):
        super().__init__(parent)
        self._host = host_obj
        self._proxy_manager = None
        self._proxy_dialog = None
        self._closed: bool = False
        self._cnhifi_bridge = cnhifi_bridge
        self._cnhifi_lane_timeout_s: float = _CNHIFI_LANE_TIMEOUT_S
        self._cnhifi_lane_cancel: threading.Event | None = None
        self._cnhifi_lane_gen: int = 0
        self._music_cnhifi_entries: tuple[CnHifiMasterEntry, ...] = ()
        self._music_cnhifi_status: str = ""
        self._music_base_items: tuple[CatalogItem, ...] = ()
        self._decorating_music: bool = False
        self._built: dict[str, bool] = {k: False for k in _TAB_ORDER}
        self._widgets: dict[str, QWidget] = {}
        self._controllers: list = []
        self._collection_stores: dict[str, object] = {}
        self._collection_ctrls: dict[str, object] = {}
        self._collection_proxies: dict[str, str | None] = {}
        self._visible_tabs: tuple[str, ...] = ("magnet", "netdisk", "ebooks")
        self._current_tab_key: str = "magnet"
        self._base_tab_labels: dict[str, str] = {
            "magnet": "资源磁力",
            "netdisk": "网盘聚合",
            "music": "音乐工坊",
            "ebooks": "电子书",
        }
        self._tab_counts: dict[str, int | None] = {k: None for k in _TAB_ORDER}
        self._tab_states: dict[str, str] = {k: "idle" for k in _TAB_ORDER}
        self._tab_errors: dict[str, str] = {k: "" for k in _TAB_ORDER}
        # Deferred async failure notes: AggregationController always emits search_finished after
        # failed (with empty pages when everything failed), so the final state is decided there.
        self._tab_failures: dict[str, str] = {k: "" for k in _TAB_ORDER}
        self._tab_generations: dict[str, int] = {k: 0 for k in _TAB_ORDER}
        self._tab_tokens: dict[str, SearchCancelToken | None] = {k: None for k in _TAB_ORDER}
        self._tab_keywords: dict[str, str] = {k: "" for k in _TAB_ORDER}
        self._tab_has_searched: dict[str, bool] = {k: False for k in _TAB_ORDER}
        self._tab_ctrl_req_ids: dict[str, int | None] = {k: None for k in _TAB_ORDER}
        self._tab_stream_progress: dict[str, tuple[int, int, int]] = {}
        self._launching_tabs: set[str] = set()
        self._last_fed_keyword: str = ""
        self._search_generation: int = 0
        self._syncing_query: bool = False
        self._interrupted_keyword: str = ""
        self._interrupted_tabs: dict[str, str] = {}
        self._interrupted_all_tabs: bool = False
        self._auto_resume_on_show: bool = False
        self._retired_magnet_url: str = ""
        self._last_admission_receipt: AdmissionReceipt | None = None

        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 14, 20, 12)
        lay.setSpacing(8)

        # Row 1: Unified Page Header + 3-way Acquisition Segment + active source button
        self.seg = PillSegment(
            [(k, self._base_tab_labels[k]) for k in self._visible_tabs],
            self,
        )
        self.seg.changed.connect(self._on_tab_changed)

        self.page_header = StudioPageHeader("全网搜源", segment=self.seg, parent=self)
        self.src_btn = QPushButton("磁力源", self)
        self.src_btn.setProperty("chrome", "tool")
        self.src_btn.setProperty("tier", "ghost")
        self.src_btn.setFixedHeight(28)
        self.src_btn.setIcon(studio_theme.icon("sliders", "muted", 13))
        self.src_btn.setCursor(Qt.PointingHandCursor)
        self.src_btn.setToolTip("管理当前分区的搜索源")
        self.src_btn.clicked.connect(self._open_active_sources)
        self.page_header.add_action(self.src_btn)
        lay.addWidget(self.page_header)

        # Row 2: Dedicated full-width primary search toolbar (zero clipping even at 940x620)
        self.search_toolbar = QWidget(self)
        self.search_toolbar.setObjectName("discoverSearchToolbar")
        tb_lay = QHBoxLayout(self.search_toolbar)
        tb_lay.setContentsMargins(0, 0, 0, 0)
        tb_lay.setSpacing(8)

        self.fed_input = QLineEdit(self.search_toolbar)
        self.fed_input.setAccessibleName("搜索磁力、网盘和电子书")
        self.fed_input.setClearButtonEnabled(True)
        self.fed_input.setMinimumWidth(140)
        self.fed_input.setFixedHeight(32)
        self.fed_input.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self._fed_search_act = self.fed_input.addAction(
            studio_theme.icon("search", "muted", 14), QLineEdit.LeadingPosition
        )
        self.fed_input.returnPressed.connect(self._search_current_tab)
        self.fed_input.textChanged.connect(self._on_fed_input_changed)
        tb_lay.addWidget(self.fed_input, 1)

        self.search_cur_btn = QPushButton("搜当前", self.search_toolbar)
        self.search_cur_btn.setProperty("tier", "primary")
        self.search_cur_btn.setFixedHeight(32)
        self.search_cur_btn.setCursor(Qt.PointingHandCursor)
        self.search_cur_btn.setToolTip("搜索当前选中分区")
        self.search_cur_btn.clicked.connect(self._search_current_tab)
        tb_lay.addWidget(self.search_cur_btn)

        self.fed_btn = QPushButton("三源齐搜", self.search_toolbar)
        self.fed_btn.setProperty("chrome", "tool")
        self.fed_btn.setProperty("tier", "ghost")
        self.fed_btn.setFixedHeight(28)
        self.fed_btn.setIcon(studio_theme.icon("layers", "muted", 13))
        self.fed_btn.setCursor(Qt.PointingHandCursor)
        self.fed_btn.setToolTip("同时搜索磁力、网盘和电子书")
        self.fed_btn.clicked.connect(lambda: self.search_all_tabs(self.fed_input.text()))
        tb_lay.addWidget(self.fed_btn)

        self.retry_search_btn = QPushButton("重试", self.search_toolbar)
        self.retry_search_btn.setProperty("chrome", "tool")
        self.retry_search_btn.setProperty("tier", "ghost")
        self.retry_search_btn.setFixedHeight(28)
        self.retry_search_btn.setIcon(studio_theme.icon("sync", "muted", 13))
        self.retry_search_btn.setCursor(Qt.PointingHandCursor)
        self.retry_search_btn.setToolTip("重试失败分区，保留其他结果")
        self.retry_search_btn.clicked.connect(self._retry_current_tab)
        self.retry_search_btn.hide()
        tb_lay.addWidget(self.retry_search_btn)

        # Contextual CTA only shown when a source fails with proxy/network error
        self.proxy_hint_btn = QPushButton("搜索代理", self.search_toolbar)
        self.proxy_hint_btn.setProperty("chrome", "tool")
        self.proxy_hint_btn.setProperty("tier", "ghost")
        self.proxy_hint_btn.setFixedHeight(28)
        self.proxy_hint_btn.setIcon(studio_theme.icon("globe", "muted", 13))
        self.proxy_hint_btn.setCursor(Qt.PointingHandCursor)
        self.proxy_hint_btn.setToolTip("来源连接受限，可配置搜索代理")
        self.proxy_hint_btn.clicked.connect(self.open_proxy_manager)
        self.proxy_hint_btn.hide()
        tb_lay.addWidget(self.proxy_hint_btn)
        lay.addWidget(self.search_toolbar)

        self.search_history_bar = _SafeSearchHistoryBar(self, max_visible=8)
        self.search_history_bar.bind_callbacks(
            load_fn=lambda: shared_search_history_store().list_recent("discover", limit=8),
            on_select=self._select_search_history,
            remove_fn=self._remove_search_history,
            clear_fn=self._clear_search_history,
        )
        lay.addWidget(self.search_history_bar)

        hdr_div = QFrame(self)
        hdr_div.setObjectName("studioDialogDivider")
        hdr_div.setFixedHeight(1)
        lay.addWidget(hdr_div)

        # Contextual per-tab state strip (idle guidance / empty 0-hit / network error / bt_retired / interrupted)
        self.state_strip = QFrame(self)
        self.state_strip.setObjectName("discoverStateStrip")
        strip_lay = QHBoxLayout(self.state_strip)
        strip_lay.setContentsMargins(12, 8, 12, 8)
        strip_lay.setSpacing(10)

        self.state_badge = QLabel("待搜索", self.state_strip)
        self.state_badge.setObjectName("discoverStateBadge")
        self.state_badge.setTextFormat(Qt.PlainText)
        self.state_badge.setAlignment(Qt.AlignCenter)
        self.state_badge.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        strip_lay.addWidget(self.state_badge, 0, Qt.AlignVCenter)

        self.state_message_lbl = QLabel(_IDLE_GUIDANCE["magnet"], self.state_strip)
        self.state_message_lbl.setObjectName("discoverStateMessage")
        self.state_message_lbl.setTextFormat(Qt.PlainText)
        self.state_message_lbl.setWordWrap(True)
        self.state_message_lbl.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        strip_lay.addWidget(self.state_message_lbl, 1)

        self.state_retry_btn = QPushButton("重试", self.state_strip)
        self.state_retry_btn.setObjectName("discoverStateRetryBtn")
        self.state_retry_btn.setProperty("tier", "primary")
        self.state_retry_btn.setFixedHeight(28)
        self.state_retry_btn.setCursor(Qt.PointingHandCursor)
        self.state_retry_btn.setToolTip("重试当前分区搜索")
        self.state_retry_btn.clicked.connect(self._retry_current_tab)
        self.state_retry_btn.hide()
        strip_lay.addWidget(self.state_retry_btn)

        self.state_network_btn = QPushButton("网络/代理设置", self.state_strip)
        self.state_network_btn.setObjectName("discoverStateNetworkBtn")
        self.state_network_btn.setProperty("chrome", "tool")
        self.state_network_btn.setProperty("tier", "ghost")
        self.state_network_btn.setFixedHeight(28)
        self.state_network_btn.setCursor(Qt.PointingHandCursor)
        self.state_network_btn.setToolTip("打开网络与代理设置")
        self.state_network_btn.clicked.connect(self._request_network_settings)
        self.state_network_btn.hide()
        strip_lay.addWidget(self.state_network_btn)

        self.state_bt_settings_btn = QPushButton("前往 BT 设置", self.state_strip)
        self.state_bt_settings_btn.setObjectName("discoverStateBtSettingsBtn")
        self.state_bt_settings_btn.setProperty("tier", "primary")
        self.state_bt_settings_btn.setFixedHeight(28)
        self.state_bt_settings_btn.setCursor(Qt.PointingHandCursor)
        self.state_bt_settings_btn.setToolTip("打开内置 BT 引擎设置")
        self.state_bt_settings_btn.clicked.connect(self.open_bt_settings.emit)
        self.state_bt_settings_btn.hide()
        strip_lay.addWidget(self.state_bt_settings_btn)

        self.state_copy_magnet_btn = QPushButton("复制磁链", self.state_strip)
        self.state_copy_magnet_btn.setObjectName("discoverStateCopyMagnetBtn")
        self.state_copy_magnet_btn.setProperty("chrome", "tool")
        self.state_copy_magnet_btn.setProperty("tier", "ghost")
        self.state_copy_magnet_btn.setFixedHeight(28)
        self.state_copy_magnet_btn.setCursor(Qt.PointingHandCursor)
        self.state_copy_magnet_btn.setToolTip("复制磁力链接到剪贴板")
        self.state_copy_magnet_btn.clicked.connect(self._copy_retired_magnet)
        self.state_copy_magnet_btn.hide()
        strip_lay.addWidget(self.state_copy_magnet_btn)

        self.state_primary_btn = QPushButton("输入关键词", self.state_strip)
        self.state_primary_btn.setObjectName("discoverStatePrimaryBtn")
        self.state_primary_btn.setProperty("chrome", "tool")
        self.state_primary_btn.setProperty("tier", "ghost")
        self.state_primary_btn.setFixedHeight(28)
        self.state_primary_btn.setCursor(Qt.PointingHandCursor)
        self.state_primary_btn.clicked.connect(self._on_state_primary_clicked)
        strip_lay.addWidget(self.state_primary_btn)

        self.state_secondary_btn = QPushButton("管理搜索源", self.state_strip)
        self.state_secondary_btn.setObjectName("discoverStateSecondaryBtn")
        self.state_secondary_btn.setProperty("chrome", "tool")
        self.state_secondary_btn.setProperty("tier", "ghost")
        self.state_secondary_btn.setFixedHeight(28)
        self.state_secondary_btn.setCursor(Qt.PointingHandCursor)
        self.state_secondary_btn.clicked.connect(self._on_state_secondary_clicked)
        strip_lay.addWidget(self.state_secondary_btn)
        lay.addWidget(self.state_strip)

        # Music-tab HiFi quality summary strip & Personal HiFi Radar quick-action chip
        self.music_hifi_bar = QFrame(self)
        self.music_hifi_bar.setObjectName("discoverMusicHifiBar")
        mh_lay = QHBoxLayout(self.music_hifi_bar)
        mh_lay.setContentsMargins(12, 6, 12, 6)
        mh_lay.setSpacing(8)
        self._music_hifi_lay = mh_lay

        self.music_hifi_lead_lbl = QLabel("HiFi 无损优先", self.music_hifi_bar)
        self.music_hifi_lead_lbl.setObjectName("discoverMusicHifiLead")
        self.music_hifi_lead_lbl.setTextFormat(Qt.PlainText)
        self.music_hifi_lead_lbl.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        mh_lay.addWidget(self.music_hifi_lead_lbl, 0, Qt.AlignVCenter)

        self._music_tier_chips: dict[str, QLabel] = {}
        for tier_key in _QUALITY_TIER_ORDER:
            chip = QLabel(_QUALITY_TIER_DISPLAY[tier_key], self.music_hifi_bar)
            chip.setObjectName("discoverMusicTierChip")
            chip.setProperty("qualityTier", tier_key)
            chip.setAccessibleName(f"音质档位 {_QUALITY_TIER_DISPLAY[tier_key]}")
            chip.setTextFormat(Qt.PlainText)
            chip.setAlignment(Qt.AlignCenter)
            chip.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
            mh_lay.addWidget(chip, 0, Qt.AlignVCenter)
            self._music_tier_chips[tier_key] = chip

        self.music_cnhifi_status_lbl = QLabel("", self.music_hifi_bar)
        self.music_cnhifi_status_lbl.setObjectName("discoverMusicCnhifiStatus")
        self.music_cnhifi_status_lbl.setTextFormat(Qt.PlainText)
        self.music_cnhifi_status_lbl.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        self.music_cnhifi_status_lbl.hide()
        mh_lay.addWidget(self.music_cnhifi_status_lbl, 0, Qt.AlignVCenter)

        mh_lay.addStretch(1)

        self.music_radar_btn = QPushButton("私人 HiFi 雷达", self.music_hifi_bar)
        self.music_radar_btn.setObjectName("discoverMusicRadarBtn")
        self.music_radar_btn.setAccessibleName("私人 HiFi 雷达")
        self.music_radar_btn.setToolTip("打开私人 HiFi 无损雷达")
        self.music_radar_btn.setIcon(studio_theme.icon("radio", "accent", 13))
        self.music_radar_btn.setCursor(Qt.PointingHandCursor)
        self.music_radar_btn.setFocusPolicy(Qt.StrongFocus)
        self.music_radar_btn.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.music_radar_btn.clicked.connect(self.open_music_radar_requested.emit)
        mh_lay.addWidget(self.music_radar_btn, 0, Qt.AlignVCenter)

        self.music_hifi_bar.hide()
        lay.addWidget(self.music_hifi_bar)

        self._cnhifi_lane_ready.connect(self._on_cnhifi_lane_ready, Qt.QueuedConnection)

        # Borderless workspace host so child tables never sit inside a double outer card border
        self.card = QWidget(self)
        card_lay = QVBoxLayout(self.card)
        card_lay.setContentsMargins(0, 0, 0, 0)
        card_lay.setSpacing(6)
        self.loading_shimmer = ShimmerSkeleton(self.card, rows=2, card_height=42)
        self.loading_shimmer.setObjectName("discoverLoadingShimmer")
        self.loading_shimmer.hide()
        card_lay.addWidget(self.loading_shimmer, 0)
        self.stack = FadeSlideStack(self.card)
        for _k in _TAB_ORDER:
            holder = QWidget(self.stack)
            hl = QVBoxLayout(holder)
            hl.setContentsMargins(0, 0, 0, 0)
            skel = ShimmerSkeleton(holder, rows=5, card_height=56)
            hl.addWidget(skel)
            hl.addStretch(1)
            self.stack.addWidget(holder)
        card_lay.addWidget(self.stack, 1)
        lay.addWidget(self.card, 1)

        _bind_theme_changed(self, "apply_theme")
        self._refresh_tab_state_strip()
        self.apply_theme()

    # ------------------------------------------------------------------ theme & contrast
    def theme_contrast_pairs(self) -> dict[str, tuple[str, str]]:
        """Expose active foreground/background hex pairs for 4-theme WCAG AA verification."""
        card_bg = studio_theme.token("card")
        card2_bg = studio_theme.token("card2")
        accent_bg = studio_theme.token("accent")
        accent_tint = studio_theme.token("accent_bg")
        warn_bg = studio_theme.token("warn_bg")
        ok_bg = studio_theme.token("ok_bg")
        return {
            "state_text": (ensure_wcag_foreground(studio_theme.token("text"), card_bg), card_bg),
            "state_muted": (ensure_wcag_foreground(studio_theme.token("muted"), card_bg), card_bg),
            "badge_idle": (ensure_wcag_foreground(studio_theme.token("muted"), card2_bg), card2_bg),
            "badge_empty": (ensure_wcag_foreground(studio_theme.token("warn"), card2_bg), card2_bg),
            "badge_error": (ensure_wcag_foreground(studio_theme.token("err"), card_bg), card_bg),
            "badge_bt_retired": (ensure_wcag_foreground(studio_theme.token("warn"), card_bg), card_bg),
            "primary_btn": (ensure_wcag_foreground(studio_theme.token("accent_fg"), accent_bg), accent_bg),
            "music_hifi_lead": (ensure_wcag_foreground(studio_theme.token("text"), card_bg), card_bg),
            "music_radar_btn": (ensure_wcag_foreground(studio_theme.token("accent"), accent_tint), accent_tint),
            "music_badge_dsd": (ensure_wcag_foreground(studio_theme.token("warn"), warn_bg), warn_bg),
            "music_badge_master": (ensure_wcag_foreground(studio_theme.token("accent"), accent_tint), accent_tint),
            "music_badge_hires": (ensure_wcag_foreground(studio_theme.token("accent"), card2_bg), card2_bg),
            "music_badge_flac": (ensure_wcag_foreground(studio_theme.token("ok"), ok_bg), ok_bg),
        }

    def _quality_badge_palette(self, tier: str) -> tuple[str, str, str]:
        """Return ``(fg_hex, bg_hex, border_hex)`` for a music quality badge tier."""
        pairs = self.theme_contrast_pairs()
        border_strong = studio_theme.token("border_strong")
        if tier == "dsd":
            fg, bg = pairs["music_badge_dsd"]
            return fg, bg, studio_theme.token("warn")
        if tier == "master":
            fg, bg = pairs["music_badge_master"]
            return fg, bg, studio_theme.token("accent")
        if tier == "hires":
            fg, bg = pairs["music_badge_hires"]
            return fg, bg, border_strong
        fg, bg = pairs["music_badge_flac"]
        return fg, bg, border_strong

    def _sync_music_hifi_bar_style(self) -> None:
        if not hasattr(self, "music_hifi_bar") or not shiboken6.isValid(self.music_hifi_bar):
            return
        pairs = self.theme_contrast_pairs()
        lead_fg, card_bg = pairs["music_hifi_lead"]
        muted_fg, _ = pairs["state_muted"]
        radar_fg, radar_bg = pairs["music_radar_btn"]
        border_col = studio_theme.token("border")
        border_strong = studio_theme.token("border_strong")
        accent_col = studio_theme.token("accent")
        hover_col = studio_theme.token("hover")
        pressed_col = studio_theme.token("pressed")

        app = QApplication.instance()
        ui_font = QFont(app.font()) if isinstance(app, QApplication) else QFont(self.font())
        base_pt = ui_font.pointSizeF() if ui_font.pointSizeF() > 0 else 9.5

        lead_font = QFont(ui_font)
        lead_font.setWeight(QFont.Weight.DemiBold)
        self.music_hifi_lead_lbl.setFont(lead_font)
        lead_h = _measure_font_height(lead_font, self.music_hifi_lead_lbl.text() or "HiFi 无损优先")
        self.music_hifi_lead_lbl.setMinimumHeight(lead_h + 2)
        self.music_hifi_lead_lbl.setStyleSheet(
            f"QLabel#discoverMusicHifiLead {{ color: {lead_fg}; background: transparent; }}"
        )

        chip_font = QFont(ui_font)
        chip_font.setPointSizeF(round(max(8.0, base_pt * 0.86), 1))
        chip_font.setWeight(QFont.Weight.DemiBold)
        chip_th = _measure_font_height(chip_font, "Master DSD128 Hi-Res FLAC 无损Agqy")
        chip_py = max(1, round(chip_th * 0.14))
        chip_px = max(7, round(chip_th * 0.42))
        chip_h = max(20, chip_th + 2 * chip_py + 4)
        chip_r = chip_h // 2

        for tier_key, chip in self._music_tier_chips.items():
            fg, bg, brd = self._quality_badge_palette(tier_key)
            chip.setFont(chip_font)
            chip.setMinimumHeight(chip_h)
            chip.setStyleSheet(
                f"QLabel#discoverMusicTierChip {{ background: {bg}; color: {fg}; "
                f"border: 1px solid {brd}; border-radius: {chip_r}px; "
                f"padding: {chip_py}px {chip_px}px; font-weight: 600; }}"
            )

        self.music_cnhifi_status_lbl.setFont(ui_font)
        st_h = _measure_font_height(ui_font, self.music_cnhifi_status_lbl.text() or "CNHiFi 母带 +9")
        self.music_cnhifi_status_lbl.setMinimumHeight(st_h + 2)
        self.music_cnhifi_status_lbl.setStyleSheet(
            f"QLabel#discoverMusicCnhifiStatus {{ color: {muted_fg}; background: transparent; }}"
        )

        radar_font = QFont(ui_font)
        radar_font.setWeight(QFont.Weight.DemiBold)
        self.music_radar_btn.setFont(radar_font)
        radar_th = _measure_font_height(radar_font, "私人 HiFi 雷达 Agqy")
        radar_py = max(3, round(radar_th * 0.22))
        radar_px = max(10, round(radar_th * 0.62))
        radar_h = max(28, radar_th + 2 * radar_py + 4)
        radar_r = radar_h // 2
        self.music_radar_btn.setFixedHeight(radar_h)
        self.music_radar_btn.setStyleSheet(
            f"QPushButton#discoverMusicRadarBtn {{ background: {radar_bg}; color: {radar_fg}; "
            f"border: 1px solid {accent_col}; border-radius: {radar_r}px; "
            f"padding: {radar_py}px {radar_px}px; font-weight: 600; }}"
            f"QPushButton#discoverMusicRadarBtn:hover {{ background: {hover_col}; border-color: {border_strong}; }}"
            f"QPushButton#discoverMusicRadarBtn:pressed {{ background: {pressed_col}; }}"
            f"QPushButton#discoverMusicRadarBtn:focus {{ border: 1.5px solid {accent_col}; }}"
        )

        self.music_hifi_bar.setStyleSheet(
            f"QFrame#discoverMusicHifiBar {{ background: {card_bg}; border: 1px solid {border_col}; border-radius: 10px; }}"
        )
        bar_min_h = max(38, max(radar_h, chip_h, lead_h) + 14)
        self.music_hifi_bar.setMinimumHeight(bar_min_h)

    def apply_theme(self, _name: str = "") -> None:
        self._refresh_header_icons()
        try:
            pairs = self.theme_contrast_pairs()
            text_fg, card_bg = pairs["state_text"]
            btn_fg, btn_bg = pairs["primary_btn"]
            border_col = studio_theme.token("border")
            state = self._tab_states.get(self.current_tab(), "idle")
            if state == "error":
                badge_fg, badge_bg = pairs["badge_error"]
                strip_border = badge_fg
            elif state in ("bt_retired", "interrupted", "empty"):
                badge_fg, badge_bg = pairs["badge_bt_retired"]
                strip_border = border_col
            else:
                badge_fg, badge_bg = pairs["badge_idle"]
                strip_border = border_col

            self.state_strip.setStyleSheet(
                f"QFrame#discoverStateStrip {{ background: {card_bg}; border: 1px solid {strip_border}; border-radius: 10px; }}"
            )
            self.state_badge.setStyleSheet(
                f"QLabel#discoverStateBadge {{ background: {badge_bg}; color: {badge_fg}; "
                f"border: 1px solid {border_col}; border-radius: 9px; padding: 2px 9px; font-weight: 600; }}"
            )
            self.state_message_lbl.setStyleSheet(
                f"QLabel#discoverStateMessage {{ color: {text_fg}; background: transparent; }}"
            )
            primary_qss = (
                f"QPushButton {{ background: {btn_bg}; color: {btn_fg}; border: none; "
                f"border-radius: 7px; padding: 0 12px; font-weight: 600; }}"
            )
            for pbtn in (self.search_cur_btn, self.state_retry_btn, self.state_bt_settings_btn):
                pbtn.setStyleSheet(primary_qss)
            self._sync_music_hifi_bar_style()
            mw = self._widgets.get("music")
            if mw is not None and shiboken6.isValid(mw) and hasattr(mw, "results_table"):
                self._decorate_music_table_badges(mw)
        except RuntimeError:
            pass

    def _refresh_header_icons(self, _name: str = "") -> None:
        try:
            if hasattr(self, "_fed_search_act"):
                self._fed_search_act.setIcon(studio_theme.icon("search", "muted", 14))
            if hasattr(self, "fed_btn"):
                self.fed_btn.setIcon(studio_theme.icon("layers", "muted", 13))
            if hasattr(self, "retry_search_btn"):
                self.retry_search_btn.setIcon(studio_theme.icon("sync", "muted", 13))
            if hasattr(self, "proxy_hint_btn"):
                self.proxy_hint_btn.setIcon(studio_theme.icon("globe", "muted", 13))
            if hasattr(self, "src_btn"):
                self.src_btn.setIcon(studio_theme.icon("sliders", "muted", 13))
            if hasattr(self, "music_radar_btn"):
                radar_fg, _ = self.theme_contrast_pairs()["music_radar_btn"]
                self.music_radar_btn.setIcon(
                    studio_theme.icon("radio", "accent", 13, color_override=radar_fg)
                )
        except RuntimeError:
            pass

    def changeEvent(self, event) -> None:  # noqa: N802
        super().changeEvent(event)
        et = event.type()
        dpr_ev = getattr(QEvent, "DevicePixelRatioChange", None)
        if et in (QEvent.FontChange, QEvent.ApplicationFontChange, QEvent.StyleChange) or (
            dpr_ev is not None and et == dpr_ev
        ):
            self._sync_music_hifi_bar_style()
            mw = self._widgets.get("music")
            if mw is not None and shiboken6.isValid(mw) and hasattr(mw, "results_table"):
                self._decorate_music_table_badges(mw)

    # ------------------------------------------------------------------ Music HiFi & CNHiFi Master Lane
    def set_cnhifi_bridge(self, bridge, *, timeout_s: float | None = None) -> None:
        """Bind a ``CnHifiDirectMasterBridge`` (or mock) for bounded non-blocking master lookup."""
        self._cancel_cnhifi_lane()
        self._cnhifi_bridge = bridge
        if timeout_s is not None:
            self._cnhifi_lane_timeout_s = max(0.05, min(2.0, float(timeout_s)))

    def cnhifi_bridge(self):
        """Return the active ``CnHifiDirectMasterBridge`` (lazy-created with offline showcase off)."""
        if self._cnhifi_bridge is None:
            self._cnhifi_bridge = CnHifiDirectMasterBridge(
                search_timeout_s=self._cnhifi_lane_timeout_s,
                include_offline_showcase=False,
            )
        return self._cnhifi_bridge

    def _cancel_cnhifi_lane(self) -> None:
        ev = self._cnhifi_lane_cancel
        if ev is not None:
            ev.set()
            self._cnhifi_lane_cancel = None
        if self._music_cnhifi_status == "searching":
            self._music_cnhifi_status = ""

    def _start_cnhifi_master_lane(
        self,
        keyword: str,
        *,
        generation: int,
        token: SearchCancelToken | None = None,
    ) -> bool:
        """Launch a bounded non-blocking CNHiFi direct master lookup in parallel without delaying results."""
        self._cancel_cnhifi_lane()
        self._music_cnhifi_entries = ()
        self._music_cnhifi_status = ""
        self._music_base_items = ()
        clean_kw = str(keyword or "").strip()
        if self._closed or not clean_kw:
            return False
        try:
            bridge = self.cnhifi_bridge()
        except Exception:
            return False
        if bridge is None:
            return False
        is_cfg = getattr(bridge, "is_configured", None)
        if callable(is_cfg):
            try:
                if not is_cfg():
                    self._refresh_music_hifi_bar()
                    return False
            except Exception:
                self._refresh_music_hifi_bar()
                return False
        search_fn = getattr(bridge, "search_master_entries", None)
        if not callable(search_fn):
            return False

        cancel_ev = threading.Event()
        self._cnhifi_lane_cancel = cancel_ev
        self._cnhifi_lane_gen = int(generation)
        self._music_cnhifi_status = "searching"
        self._refresh_music_hifi_bar()
        timeout_s = max(0.05, min(2.0, float(self._cnhifi_lane_timeout_s)))

        def _worker() -> None:
            entries: tuple[CnHifiMasterEntry, ...] = ()
            try:
                if not cancel_ev.is_set() and (token is None or token.active):
                    raw = search_fn(
                        clean_kw,
                        limit=8,
                        stop=cancel_ev,
                        timeout_s=timeout_s,
                    )
                    if raw:
                        entries = tuple(
                            e for e in raw if isinstance(e, (CnHifiMasterEntry, CatalogItem))
                        )
            except Exception:
                entries = ()
            if cancel_ev.is_set() or self._closed:
                return
            if token is not None and token.cancelled:
                return
            try:
                if shiboken6.isValid(self):
                    self._cnhifi_lane_ready.emit(int(generation), clean_kw, entries)
            except RuntimeError:
                pass

        th = threading.Thread(target=_worker, name="discover-cnhifi-lane", daemon=True)
        th.start()
        return True

    def _on_cnhifi_lane_ready(self, generation: int, keyword: str, entries_obj: object) -> None:
        if self._closed or not shiboken6.isValid(self):
            return
        if not self.is_search_current("music", generation=generation, keyword=keyword):
            return
        entries = tuple(
            e for e in (entries_obj or ()) if isinstance(e, (CnHifiMasterEntry, CatalogItem))
        )
        self._music_cnhifi_entries = entries
        self._music_cnhifi_status = "ready" if entries else "empty"
        cur_state = self._tab_states.get("music", "idle")
        if cur_state in ("ok", "empty"):
            w = self._widgets.get("music")
            self._apply_music_hifi_enhancement(widget=w, keyword=keyword)
            if w is not None and hasattr(w, "results_table"):
                new_count = int(w.results_table.rowCount())
            elif w is not None:
                new_count = len(getattr(w, "_all_items", ()))
            else:
                new_count = len(entries)
            if new_count > 0 or cur_state == "ok":
                self._update_tab_count("music", new_count)
        else:
            self._refresh_music_hifi_bar()

    def _apply_music_hifi_enhancement(
        self,
        *,
        widget: QWidget | None = None,
        keyword: str = "",
    ) -> list[CatalogItem]:
        """Merge CNHiFi direct masters, rank DSD/Master/Hi-Res/FLAC first, and paint row badges."""
        w = widget if widget is not None else self._widgets.get("music")
        if w is None or not shiboken6.isValid(w):
            self._refresh_music_hifi_bar()
            return []

        raw_existing = tuple(getattr(w, "_all_items", ()) or ())
        if not self._music_base_items and raw_existing:
            self._music_base_items = tuple(
                it
                for it in raw_existing
                if isinstance(it, CatalogItem)
                and "cnhifi:direct_master_bridge" not in (it.evidence or ())
            )
        base_items = self._music_base_items if self._music_base_items else raw_existing
        cnhifi_items: list[CatalogItem] = []
        for entry in self._music_cnhifi_entries:
            if isinstance(entry, CnHifiMasterEntry):
                cnhifi_items.append(entry.to_catalog_item())
            elif isinstance(entry, CatalogItem):
                cnhifi_items.append(entry)

        merged_input = [it for it in (*base_items, *cnhifi_items) if isinstance(it, CatalogItem)]
        if not merged_input:
            self._refresh_music_hifi_bar()
            return []

        ranked = rank_music_catalog_items(merged_input, keyword=keyword)
        if hasattr(w, "_show_items") and hasattr(w, "results_table"):
            self._decorating_music = True
            try:
                w._all_items = tuple(ranked)
                if hasattr(w, "_populate_filters"):
                    w._populate_filters(w._all_items)
                shown = w._filtered(w._all_items) if hasattr(w, "_filtered") else list(w._all_items)
                w._show_items(shown)
                self._decorate_music_table_badges(w)
                if cnhifi_items and shown and hasattr(w, "status_label") and shiboken6.isValid(w.status_label):
                    w.status_label.setText(
                        f"找到 {len(shown)} 项（含 CNHiFi 母带 {len(cnhifi_items)} 项，无损优先排序）。"
                    )
            finally:
                self._decorating_music = False
        self._refresh_music_hifi_bar()
        return ranked

    def _on_music_workspace_results_updated(self, w: QWidget) -> None:
        if self._closed or self._decorating_music:
            return
        if w is None or not shiboken6.isValid(w):
            return
        self._decorate_music_table_badges(w)
        self._refresh_music_hifi_bar()

    def _on_music_workspace_search_status(self, status: str, w: QWidget) -> None:
        if self._closed or "music" in self._launching_tabs:
            return
        if status == "searching":
            box = self._child_query_box(w)
            kw = box.text().strip() if box is not None else ""
            if kw:
                tok = self._begin_tab_search("music", kw)
                self._record_ctrl_req_id("music", w)
                self._start_cnhifi_master_lane(kw, generation=tok.generation, token=tok)

    def _decorate_music_table_badges(self, w: QWidget) -> None:
        """Render Master / DSD / Hi-Res / FLAC quality badges cleanly on MusicWorkspace rows."""
        table = getattr(w, "results_table", None)
        items_map = getattr(w, "_items", None)
        if table is None or not shiboken6.isValid(table) or not isinstance(items_map, dict):
            return
        if table.columnCount() < 5:
            return

        app = QApplication.instance()
        ui_font = QFont(app.font()) if isinstance(app, QApplication) else QFont(self.font())
        base_pt = ui_font.pointSizeF() if ui_font.pointSizeF() > 0 else 9.5

        badge_font = QFont(ui_font)
        badge_font.setPointSizeF(round(max(8.0, base_pt * 0.82), 1))
        badge_font.setWeight(QFont.Weight.DemiBold)
        src_font = QFont(ui_font)
        src_font.setPointSizeF(round(max(8.0, base_pt * 0.84), 1))

        badge_fm = QFontMetrics(badge_font)
        src_fm = QFontMetrics(src_font)
        badge_th = _measure_font_height(badge_font, "DSD128 Master Hi-Res FLAC Agqy")
        src_th = _measure_font_height(src_font, "CNHiFi 母带 QQ音乐 Agqy")
        badge_py = max(1, round(badge_th * 0.10))
        badge_px = max(6, round(badge_th * 0.36))
        badge_h = max(18, badge_th + 2 * badge_py + 2)
        badge_r = badge_h // 2

        card_bg = studio_theme.token("surface")
        muted_fg = ensure_wcag_foreground(studio_theme.token("muted"), card_bg)

        max_col_w = 148
        has_any_badge = False
        items = list(items_map.values())
        for row, item in enumerate(items):
            if row >= table.rowCount():
                break
            cell = table.item(row, 4)
            if cell is None:
                continue
            raw_source = str(cell.data(_SOURCE_TEXT_ROLE) or cell.text() or "").strip()
            if not raw_source or raw_source == "cnhifi_music":
                raw_source = "CNHiFi 母带" if _is_cnhifi_catalog_item(item) else (item.provider_id or "公开源")
            cell.setData(_SOURCE_TEXT_ROLE, raw_source)

            badge = classify_music_quality_badge(item)
            if badge is None:
                if table.cellWidget(row, 4) is not None:
                    table.removeCellWidget(row, 4)
                cell.setText(raw_source)
                cell.setData(_QUALITY_BADGE_ROLE, "")
                cell.setData(_QUALITY_TIER_ROLE, "")
                continue

            has_any_badge = True
            cell.setData(_QUALITY_BADGE_ROLE, badge.label)
            cell.setData(_QUALITY_TIER_ROLE, badge.tier)
            cell.setText("")
            tip_text = _clamp_tooltip_20(f"{badge.detail or badge.label} · {raw_source}")
            cell.setToolTip(tip_text)

            fg, bg, brd = self._quality_badge_palette(badge.tier)
            holder = QWidget(table)
            holder.setObjectName("discoverMusicQualityCell")
            holder.setAttribute(Qt.WA_TransparentForMouseEvents, True)
            holder.setStyleSheet("background: transparent; border: none;")
            vlay = QVBoxLayout(holder)
            vlay.setContentsMargins(4, 3, 4, 3)
            vlay.setSpacing(2)
            vlay.setAlignment(Qt.AlignVCenter)

            badge_lbl = QLabel(badge.label, holder)
            badge_lbl.setObjectName("discoverMusicQualityBadge")
            badge_lbl.setProperty("qualityTier", badge.tier)
            badge_lbl.setAccessibleName(f"音质 {badge.label}")
            badge_lbl.setTextFormat(Qt.PlainText)
            badge_lbl.setAlignment(Qt.AlignCenter)
            badge_lbl.setFont(badge_font)
            bw = max(44, badge_fm.horizontalAdvance(badge.label) + 2 * badge_px + 6)
            badge_lbl.setFixedSize(bw, badge_h)
            badge_lbl.setStyleSheet(
                f"QLabel#discoverMusicQualityBadge {{ background: {bg}; color: {fg}; "
                f"border: 1px solid {brd}; border-radius: {badge_r}px; "
                f"padding: {badge_py}px {badge_px}px; font-weight: 600; }}"
            )
            vlay.addWidget(badge_lbl, 0, Qt.AlignLeft | Qt.AlignVCenter)

            src_lbl = QLabel(raw_source, holder)
            src_lbl.setObjectName("discoverMusicSourceLabel")
            src_lbl.setTextFormat(Qt.PlainText)
            src_lbl.setFont(src_font)
            src_lbl.setMinimumHeight(src_th + 1)
            src_lbl.setStyleSheet(
                f"QLabel#discoverMusicSourceLabel {{ color: {muted_fg}; background: transparent; }}"
            )
            vlay.addWidget(src_lbl, 0, Qt.AlignLeft | Qt.AlignVCenter)

            sw = src_fm.horizontalAdvance(raw_source) + 12
            max_col_w = max(max_col_w, bw + 12, sw)
            table.setCellWidget(row, 4, holder)

        if has_any_badge:
            row_h = max(50, badge_h + src_th + 14)
            table.verticalHeader().setDefaultSectionSize(row_h)
            for r in range(table.rowCount()):
                table.setRowHeight(r, row_h)
            table.setColumnWidth(4, min(220, max_col_w))

    def music_result_badges(self) -> list[tuple[str, str]]:
        """Return ``[(title, badge_label), ...]`` for currently displayed music rows with HiFi badges."""
        w = self._widgets.get("music")
        if w is None or not shiboken6.isValid(w):
            return []
        items_map = getattr(w, "_items", None)
        if not isinstance(items_map, dict):
            return []
        out: list[tuple[str, str]] = []
        for item in items_map.values():
            badge = classify_music_quality_badge(item)
            if badge is not None:
                out.append((item.title, badge.label))
        return out

    def music_hifi_summary(self) -> dict[str, int]:
        """Summarize quality badge counts across the active Music tab results."""
        counts: dict[str, int] = {
            "dsd": 0,
            "master": 0,
            "hires": 0,
            "flac": 0,
            "cnhifi_masters": 0,
            "total": 0,
        }
        w = self._widgets.get("music")
        items: Iterable[CatalogItem] = ()
        if w is not None and shiboken6.isValid(w):
            items_map = getattr(w, "_items", None)
            if isinstance(items_map, dict) and items_map:
                items = items_map.values()
            else:
                items = getattr(w, "_all_items", ()) or ()
        for item in items:
            if not isinstance(item, CatalogItem):
                continue
            counts["total"] += 1
            if _is_cnhifi_catalog_item(item):
                counts["cnhifi_masters"] += 1
            badge = classify_music_quality_badge(item)
            if badge is not None and badge.tier in counts:
                counts[badge.tier] += 1
        return counts

    def _refresh_music_hifi_bar(self) -> None:
        if not hasattr(self, "music_hifi_bar") or not shiboken6.isValid(self.music_hifi_bar):
            return
        is_music = self.current_tab() == "music"
        self.music_hifi_bar.setVisible(is_music)
        if not is_music:
            return

        summary = self.music_hifi_summary()
        total = summary["total"]
        hifi_total = summary["dsd"] + summary["master"] + summary["hires"] + summary["flac"]

        if total == 0:
            self.music_hifi_lead_lbl.setText("HiFi 无损优先")
            for tier_key, chip in self._music_tier_chips.items():
                chip.setText(_QUALITY_TIER_DISPLAY[tier_key])
                chip.show()
        elif hifi_total > 0:
            self.music_hifi_lead_lbl.setText(f"已识别 {hifi_total} 项无损/母带")
            for tier_key, chip in self._music_tier_chips.items():
                n = summary[tier_key]
                if n > 0:
                    chip.setText(f"{_QUALITY_TIER_DISPLAY[tier_key]} {n}")
                    chip.show()
                else:
                    chip.hide()
        else:
            self.music_hifi_lead_lbl.setText("HiFi 无损优先")
            for chip in self._music_tier_chips.values():
                chip.hide()

        cnhifi_n = len(self._music_cnhifi_entries)
        if self._music_cnhifi_status == "searching":
            self.music_cnhifi_status_lbl.setText("CNHiFi 检索中…")
            self.music_cnhifi_status_lbl.show()
        elif cnhifi_n > 0:
            self.music_cnhifi_status_lbl.setText(f"CNHiFi 母带 +{cnhifi_n}")
            self.music_cnhifi_status_lbl.show()
        else:
            self.music_cnhifi_status_lbl.hide()

        self._sync_music_hifi_bar_style()

    # ------------------------------------------------------------------ state & generation API
    def active_generation(self, tab: str | None = None) -> int:
        if tab in _TAB_ORDER:
            return int(self._tab_generations.get(tab, 0))
        return int(self._search_generation)

    def active_search_token(self, tab: str) -> SearchCancelToken | None:
        return self._tab_tokens.get(tab)

    def tab_state(self, key: str | None = None) -> str:
        target = key if key in _TAB_ORDER else self.current_tab()
        return self._tab_states.get(target, "idle")

    def tab_count(self, key: str | None = None) -> int | None:
        target = key if key in _TAB_ORDER else self.current_tab()
        return self._tab_counts.get(target)

    def tab_error(self, key: str | None = None) -> str:
        target = key if key in _TAB_ORDER else self.current_tab()
        return self._tab_errors.get(target, "")

    def tab_stream_status(self, key: str | None = None) -> str:
        target = key if key in _TAB_ORDER else self.current_tab()
        prog = self._tab_stream_progress.get(target)
        if not prog:
            return ""
        done_n, total_n, found_n = prog
        return f"已响应 {done_n}/{total_n} 源 · 找到 {found_n} 条"

    def interrupted_keyword(self) -> str:
        return self._interrupted_keyword

    def is_search_current(
        self,
        tab: str,
        *,
        generation: int | None = None,
        token: SearchCancelToken | None = None,
        keyword: str | None = None,
    ) -> bool:
        if self._closed or tab not in _TAB_ORDER:
            return False
        cur_tok = self._tab_tokens.get(tab)
        cur_gen = self._tab_generations.get(tab, 0)
        if token is not None:
            if token.cancelled or cur_tok is not token or token.generation != cur_gen:
                return False
        elif generation is not None:
            if int(generation) != cur_gen:
                return False
            if cur_tok is not None and cur_tok.cancelled:
                return False
        else:
            if cur_tok is not None and cur_tok.cancelled:
                return False
        if keyword is not None:
            expected_kw = self._tab_keywords.get(tab, "")
            if expected_kw and str(keyword).strip() != expected_kw:
                return False
        return True

    def _begin_tab_search(
        self,
        key: str,
        keyword: str,
        *,
        generation: int | None = None,
        keep_count_zero: bool = False,
    ) -> SearchCancelToken:
        prev = self._tab_tokens.get(key)
        if prev is not None:
            prev.cancel()
        if generation is None:
            self._search_generation += 1
            gen = self._search_generation
        else:
            gen = int(generation)
            if gen > self._search_generation:
                self._search_generation = gen
        tok = SearchCancelToken(generation=gen, tab=key, keyword=keyword)
        self._tab_generations[key] = gen
        self._tab_tokens[key] = tok
        self._tab_keywords[key] = keyword
        self._tab_has_searched[key] = True
        self._tab_states[key] = "searching"
        self._tab_errors[key] = ""
        self._tab_failures[key] = ""
        self._tab_stream_progress.pop(key, None)
        self._tab_counts[key] = 0 if keep_count_zero else None
        if hasattr(self, "_display_counts"):
            self._display_counts.pop(key, None)
        self._interrupted_tabs.pop(key, None)
        if not self._interrupted_tabs:
            self._interrupted_keyword = ""
            self._interrupted_all_tabs = False
        self._sync_tab_badge(key)
        if self.current_tab() == key:
            self._refresh_proxy_hint()
            self._refresh_tab_state_strip()
        return tok

    def _is_tab_inflight(self, key: str) -> bool:
        if self._tab_states.get(key) == "searching":
            return True
        tok = self._tab_tokens.get(key)
        if tok is not None and tok.active and self._tab_states.get(key) == "searching":
            return True
        w = self._widgets.get(key)
        if w is not None and getattr(w, "_search_worker", None) is not None:
            return True
        ctrl = self._collection_ctrls.get(key) or (getattr(w, "controller", None) if w is not None else None)
        if ctrl is not None and getattr(ctrl, "state", "") in ("searching", "running", "waiting"):
            return True
        return False

    def _cancel_child_requests(self, key: str) -> None:
        if key == "music":
            self._cancel_cnhifi_lane()
        w = self._widgets.get(key)
        if w is not None:
            for meth in ("cancel_search", "_cancel_pending", "cancel_detail_reading", "cancel"):
                fn = getattr(w, meth, None)
                if callable(fn):
                    try:
                        fn()
                    except Exception:
                        pass
            w_ctrl = getattr(w, "controller", None)
            if w_ctrl is not None and callable(getattr(w_ctrl, "cancel", None)):
                try:
                    w_ctrl.cancel()
                except Exception:
                    pass
        col_ctrl = self._collection_ctrls.get(key)
        if col_ctrl is not None and callable(getattr(col_ctrl, "cancel", None)):
            try:
                col_ctrl.cancel()
            except Exception:
                pass

    def cancel_tab_search(self, key: str, *, remember_interrupted: bool = False) -> bool:
        if key not in _TAB_ORDER:
            return False
        was_inflight = self._is_tab_inflight(key)
        tok = self._tab_tokens.get(key)
        if tok is not None:
            tok.cancel()
        if not was_inflight:
            return False
        self._search_generation += 1
        self._tab_generations[key] = self._search_generation
        kw = (
            self._tab_keywords.get(key)
            or self._last_fed_keyword
            or (self.fed_input.text().strip() if hasattr(self, "fed_input") else "")
        )
        self._cancel_child_requests(key)
        if remember_interrupted and kw:
            self._interrupted_tabs[key] = kw
            self._interrupted_keyword = kw
            self._tab_states[key] = "interrupted"
        else:
            self._interrupted_tabs.pop(key, None)
            self._tab_states[key] = "idle"
        self._tab_stream_progress.pop(key, None)
        self._tab_counts[key] = None
        if hasattr(self, "_display_counts"):
            self._display_counts.pop(key, None)
        self._sync_tab_badge(key)
        if key == "music":
            self._refresh_music_hifi_bar()
        if self.current_tab() == key:
            self._refresh_proxy_hint()
            self._refresh_tab_state_strip()
        return True

    def cancel_all_searches(self, *, remember_interrupted: bool = False) -> list[str]:
        inflight = [k for k in _TAB_ORDER if self._is_tab_inflight(k)]
        if not inflight:
            for tok in self._tab_tokens.values():
                if tok is not None:
                    tok.cancel()
            return []
        was_multi = len(inflight) > 1
        cancelled: list[str] = []
        for k in inflight:
            if self.cancel_tab_search(k, remember_interrupted=remember_interrupted):
                cancelled.append(k)
        if remember_interrupted and cancelled:
            self._interrupted_all_tabs = was_multi
        self._refresh_tab_state_strip()
        return cancelled

    def resume_interrupted_search(self) -> bool:
        if self._closed or (not self._interrupted_tabs and not self._interrupted_keyword):
            return False
        kw = self._interrupted_keyword or next(iter(self._interrupted_tabs.values()), "")
        tabs = dict(self._interrupted_tabs)
        all_tabs = bool(self._interrupted_all_tabs)
        self._interrupted_tabs.clear()
        self._interrupted_keyword = ""
        self._interrupted_all_tabs = False
        if not kw:
            self._refresh_tab_state_strip()
            return False
        if all_tabs:
            self.search_all_tabs(kw)
            return True
        targets = list(tabs.items()) or [(self.current_tab(), kw)]
        for tab_key, tab_kw in targets:
            self.search_keyword(tab_kw or kw, tab=tab_key)
        return True

    def apply_search_results(
        self,
        key: str,
        count: int | None,
        *,
        generation: int | None = None,
        token: SearchCancelToken | None = None,
        keyword: str | None = None,
        apply_fn: Callable[[], None] | None = None,
    ) -> bool:
        """Apply search results only if the generation/token/keyword is still current."""
        if not self.is_search_current(key, generation=generation, token=token, keyword=keyword):
            return False
        if callable(apply_fn):
            apply_fn()
        self._update_tab_count(key, count)
        return True

    def apply_search_error(
        self,
        key: str,
        message: str,
        *,
        generation: int | None = None,
        token: SearchCancelToken | None = None,
        keyword: str | None = None,
    ) -> bool:
        """Apply a search error only if the generation/token/keyword is still current."""
        if not self.is_search_current(key, generation=generation, token=token, keyword=keyword):
            return False
        self._mark_tab_error(key, message)
        return True

    def show_bt_retired_state(self, magnet_url: str = "", *, tab: str = "magnet") -> None:
        target = tab if tab in _TAB_ORDER else "magnet"
        self._retired_magnet_url = str(magnet_url or "").strip()
        tok = self._tab_tokens.get(target)
        if tok is not None:
            tok.cancel()
        self._tab_states[target] = "bt_retired"
        self._tab_errors[target] = bt_policy.BT_REMOVED_MESSAGE
        self._tab_counts[target] = None
        if hasattr(self, "_display_counts"):
            self._display_counts.pop(target, None)
        self._sync_tab_badge(target)
        if self.current_tab() == target:
            self._refresh_proxy_hint()
            self._refresh_tab_state_strip()

    # ------------------------------------------------------------------ state strip UI
    def _is_network_error(self, message: str) -> bool:
        low = str(message or "").lower()
        return any(marker in low for marker in _PROXY_HINT_MARKERS)

    def _sync_loading_shimmer(self) -> None:
        shimmer = getattr(self, "loading_shimmer", None)
        if shimmer is None:
            return
        if self._closed:
            shimmer.hide()
            return
        cur = self.current_tab()
        cur_state = self._tab_states.get(cur, "idle")
        cur_count = self._tab_counts.get(cur)
        want_visible = cur_state == "searching" and (cur_count is None or int(cur_count) <= 0)
        if (not shimmer.isHidden()) != want_visible:
            shimmer.setVisible(want_visible)

    def _refresh_tab_state_strip(self) -> None:
        if not hasattr(self, "state_strip"):
            return
        cur = self.current_tab()
        state = self._tab_states.get(cur, "idle")
        kw = self._tab_keywords.get(cur) or self._interrupted_tabs.get(cur) or self._interrupted_keyword or self._last_fed_keyword

        for btn in (
            self.state_retry_btn,
            self.state_network_btn,
            self.state_bt_settings_btn,
            self.state_copy_magnet_btn,
            self.state_primary_btn,
            self.state_secondary_btn,
        ):
            btn.hide()

        if state == "ok":
            self.state_strip.hide()
            self._sync_loading_shimmer()
            return

        if state == "idle":
            self.state_badge.setText("待搜索")
            self.state_message_lbl.setText(_IDLE_GUIDANCE.get(cur, "输入关键词开始检索。"))
            self.state_primary_btn.setText("输入关键词")
            self.state_primary_btn.show()
            self.state_secondary_btn.setText("管理搜索源")
            self.state_secondary_btn.show()
        elif state == "searching":
            prog = self._tab_stream_progress.get(cur)
            if prog and prog[1] > 0:
                done_n, total_n, found_n = prog
                self.state_badge.setText(f"已响应 {done_n}/{total_n}")
                self.state_message_lbl.setText(
                    f"正在检索「{kw or '当前关键词'}」· 已响应 {done_n}/{total_n} 源 · 找到 {found_n} 条"
                )
            else:
                self.state_badge.setText("检索中")
                self.state_message_lbl.setText(f"正在检索「{kw or '当前关键词'}」，切离页面将自动取消在途请求。")
            self.state_primary_btn.setText("停止")
            self.state_primary_btn.show()
        elif state == "empty":
            self.state_badge.setText("0 条结果")
            self.state_message_lbl.setText(
                f"未找到「{kw or '该关键词'}」的匹配结果，建议更换或缩短关键词，或切换/启用更多搜索源。"
            )
            self.state_primary_btn.setText("更换关键词")
            self.state_primary_btn.show()
            self.state_secondary_btn.setText("切换搜索源")
            self.state_secondary_btn.show()
        elif state == "error":
            err_txt = self._tab_errors.get(cur) or "来源连接超时或失败，可重试或检查网络与代理设置。"
            self.state_badge.setText("检索失败")
            self.state_message_lbl.setText(err_txt)
            self.state_retry_btn.setText("重试")
            self.state_retry_btn.show()
            if self._is_network_error(err_txt):
                self.state_network_btn.show()
            else:
                self.state_secondary_btn.setText("切换搜索源")
                self.state_secondary_btn.show()
        elif state == "bt_retired":
            self.state_badge.setText("内置 BT 未开启")
            self.state_message_lbl.setText(bt_policy.BT_REMOVED_MESSAGE)
            self.state_bt_settings_btn.show()
            if self._retired_magnet_url:
                self.state_copy_magnet_btn.show()
        elif state == "interrupted":
            rec_kw = self._interrupted_tabs.get(cur) or self._interrupted_keyword or kw
            self.state_badge.setText("已中断")
            self.state_message_lbl.setText(
                f"离开页面时已取消「{rec_kw or '上次检索'}」的在途请求，可点击重试继续。"
            )
            self.state_retry_btn.setText("重试")
            self.state_retry_btn.show()
            self.state_primary_btn.setText("忽略")
            self.state_primary_btn.show()
        else:
            self.state_strip.hide()
            self._sync_loading_shimmer()
            return

        self.state_strip.show()
        self._sync_loading_shimmer()
        self.apply_theme()

    def _on_state_primary_clicked(self) -> None:
        cur = self.current_tab()
        state = self._tab_states.get(cur, "idle")
        if state in ("idle", "empty"):
            if hasattr(self, "fed_input"):
                self.fed_input.setFocus()
                if state == "empty":
                    self.fed_input.selectAll()
        elif state == "searching":
            self.cancel_tab_search(cur, remember_interrupted=False)
        elif state == "interrupted":
            self._interrupted_tabs.pop(cur, None)
            if not self._interrupted_tabs:
                self._interrupted_keyword = ""
                self._interrupted_all_tabs = False
            self._tab_states[cur] = "idle"
            self._sync_tab_badge(cur)
            self._refresh_tab_state_strip()

    def _on_state_secondary_clicked(self) -> None:
        self._open_active_sources()

    def _request_network_settings(self) -> None:
        self.open_network_settings.emit()

    def _copy_retired_magnet(self) -> None:
        if not self._retired_magnet_url:
            return
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(self._retired_magnet_url)
        self._host.toast_requested.emit("已复制磁力链接")

    # ------------------------------------------------------------------ tab switching & lifecycle
    def ensure_tab(self, key: str | None = None) -> None:
        target = key if key in _TAB_ORDER else (self.seg.current or "magnet")
        self._current_tab_key = target
        if target in self._visible_tabs:
            self.seg.set_current(target, emit=False)
        self._on_tab_changed(target)
        if hasattr(self, "retry_search_btn"):
            self.retry_search_btn.setVisible(self._tab_states.get(target) in ("error", "interrupted"))
            self._refresh_proxy_hint()

    def _refresh_proxy_hint(self) -> None:
        """Show the proxy CTA for the current tab only when its recorded failure looks network-ish."""
        if not hasattr(self, "proxy_hint_btn"):
            return
        target = self.current_tab()
        err_txt = self._tab_errors.get(target) or ""
        need_hint = self._tab_states.get(target) == "error" and self._is_network_error(err_txt)
        self.proxy_hint_btn.setVisible(need_hint)

    def _mark_tab_error(self, key: str, message: str) -> None:
        """Record an async source failure and refresh the UI hints."""
        if key not in self._base_tab_labels:
            return
        self._tab_states[key] = "error"
        self._tab_errors[key] = str(message or "").strip()
        self._tab_stream_progress.pop(key, None)
        self._tab_counts[key] = None
        if hasattr(self, "_display_counts"):
            self._display_counts.pop(key, None)
        self._sync_tab_badge(key)
        if hasattr(self, "retry_search_btn") and self.current_tab() == key:
            self.retry_search_btn.setVisible(True)
        self._refresh_proxy_hint()
        if self.current_tab() == key:
            self._refresh_tab_state_strip()

    def _note_collection_failure(
        self,
        key: str,
        message: str,
        *,
        request_id: int | None = None,
        generation: int | None = None,
        token: SearchCancelToken | None = None,
    ) -> None:
        """Stash an async controller failure until its trailing search_finished arrives."""
        if key not in self._base_tab_labels:
            return
        if not self.is_search_current(key, generation=generation, token=token):
            return
        ctrl = self._collection_ctrls.get(key)
        if request_id is not None and ctrl is not None:
            if request_id != getattr(ctrl, "generation", request_id):
                return
        self._tab_failures[key] = str(message or "").strip()

    def _on_collection_search_finished(
        self,
        key: str,
        widget: QWidget,
        controller,
        *,
        request_id: int | None = None,
        generation: int | None = None,
        token: SearchCancelToken | None = None,
    ) -> None:
        """Finalize an async search: drop stale generations; only controller failure becomes tab error."""
        if not self.is_search_current(key, generation=generation, token=token):
            return
        if request_id is not None and request_id != getattr(controller, "generation", request_id):
            return
        recorded_req = self._tab_ctrl_req_ids.get(key)
        if request_id is not None and recorded_req is not None and request_id < recorded_req:
            return
        if getattr(controller, "state", "") == "failed":
            message = self._tab_failures.pop(key, "")
            self._mark_tab_error(key, message or "来源检索失败，可重试或检查网络/代理设置")
            return
        self._tab_failures.pop(key, None)
        if key == "music":
            self._music_base_items = tuple(
                it
                for it in (getattr(widget, "_all_items", ()) or ())
                if isinstance(it, CatalogItem)
                and "cnhifi:direct_master_bridge" not in (it.evidence or ())
            )
            self._apply_music_hifi_enhancement(
                widget=widget,
                keyword=self._tab_keywords.get("music", ""),
            )
        if hasattr(widget, "results_table"):
            count = widget.results_table.rowCount()
        else:
            count = len(getattr(widget, "_all_items", ()))
        self._update_tab_count(key, count)

    def _schedule_collection_finished(self, kind: str, wk: QWidget, ctrl, rid: int, _pages) -> None:
        if self._closed or rid != getattr(ctrl, "generation", rid):
            return
        gen = self._tab_generations.get(kind, 0)
        tok = self._tab_tokens.get(kind)
        if tok is not None and tok.cancelled:
            return
        QTimer.singleShot(
            0,
            wk,
            lambda k=kind, w=wk, c=ctrl, r=rid, g=gen, t=tok: self._on_collection_search_finished(
                k, w, c, request_id=r, generation=g, token=t
            ),
        )

    def _schedule_collection_failed(self, kind: str, ctrl, rid: int, msg: str) -> None:
        if self._closed or rid != getattr(ctrl, "generation", rid):
            return
        gen = self._tab_generations.get(kind, 0)
        tok = self._tab_tokens.get(kind)
        if tok is not None and tok.cancelled:
            return
        QTimer.singleShot(
            0,
            self,
            lambda k=kind, m=msg, r=rid, g=gen, t=tok: self._note_collection_failure(
                k, m, request_id=r, generation=g, token=t
            ),
        )

    def _bind_collection_controller_signals(self, kind: str, w: QWidget, ctrl) -> None:
        if hasattr(ctrl, "search_finished"):
            ctrl.search_finished.connect(
                lambda rid, pages, wk=w, c=ctrl, k=kind: self._schedule_collection_finished(k, wk, c, rid, pages)
            )
        if hasattr(ctrl, "failed"):
            ctrl.failed.connect(
                lambda rid, msg, c=ctrl, k=kind: self._schedule_collection_failed(k, c, rid, msg)
            )

    def hideEvent(self, event) -> None:  # noqa: N802
        if hasattr(self, "loading_shimmer"):
            self.loading_shimmer.hide()
        if not self._closed:
            self.cancel_all_searches(remember_interrupted=True)
        super().hideEvent(event)

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        cur = self.current_tab()
        if not self._built.get(cur):
            self.ensure_tab(cur)
        if (self._interrupted_tabs or self._interrupted_keyword) and self._auto_resume_on_show:
            self.resume_interrupted_search()
        else:
            if hasattr(self, "retry_search_btn"):
                self.retry_search_btn.setVisible(self._tab_states.get(cur) in ("error", "interrupted"))
            self._refresh_tab_state_strip()

    @staticmethod
    def _child_query_box(widget: QWidget | None):
        if widget is None:
            return None
        for attr in ("keyword", "query_edit", "search_box", "query"):
            box = getattr(widget, attr, None)
            if box is not None and hasattr(box, "text") and hasattr(box, "setText"):
                return box
        return None

    def _on_fed_input_changed(self, text: str) -> None:
        if self._syncing_query:
            return
        cur = self.current_tab()
        box = self._child_query_box(self._widgets.get(cur))
        if box is None or box.text() == text:
            return
        self._syncing_query = True
        try:
            box.setText(text)
        finally:
            self._syncing_query = False

    def _on_child_query_changed(self, key: str, text: str) -> None:
        if self._syncing_query or key != self.current_tab():
            return
        if not hasattr(self, "fed_input") or self.fed_input.text() == text:
            return
        self._syncing_query = True
        try:
            self.fed_input.setText(text)
        finally:
            self._syncing_query = False

    def _sync_active_child_query(self, key: str) -> None:
        box = self._child_query_box(self._widgets.get(key))
        if box is None or not hasattr(self, "fed_input"):
            return
        fed_txt = self.fed_input.text()
        child_txt = box.text()
        if fed_txt == child_txt:
            return
        self._syncing_query = True
        try:
            if fed_txt:
                box.setText(fed_txt)
            elif child_txt:
                self.fed_input.setText(child_txt)
        finally:
            self._syncing_query = False

    def _collapse_embedded_search_chrome(self, key: str, w: QWidget) -> None:
        """Hide redundant top primary search controls on embedded tabs while preserving widget attributes & sync."""
        if key == "magnet":
            for attr in ("_keyword_label", "keyword", "start_button"):
                ctl = getattr(w, attr, None)
                if ctl is not None and hasattr(ctl, "hide"):
                    ctl.hide()
            actions_lay = getattr(w, "_actions_layout", None)
            if actions_lay is not None:
                insert_at = max(0, actions_lay.count() - 1)
                for attr in ("pause_button", "next_button"):
                    btn = getattr(w, attr, None)
                    if btn is not None:
                        actions_lay.insertWidget(insert_at, btn)
                        insert_at += 1
        elif key == "netdisk":
            bar = getattr(w, "_search_bar", None)
            if bar is not None and hasattr(bar, "hide"):
                bar.hide()
            else:
                for attr in ("keyword", "search_btn"):
                    ctl = getattr(w, attr, None)
                    if ctl is not None and hasattr(ctl, "hide"):
                        ctl.hide()
        elif key == "ebooks":
            for attr in ("query_edit", "search_button"):
                ctl = getattr(w, attr, None)
                if ctl is not None and hasattr(ctl, "hide"):
                    ctl.hide()

        box = self._child_query_box(w)
        if box is not None and hasattr(box, "textChanged"):
            box.textChanged.connect(lambda txt, k=key: self._on_child_query_changed(k, txt))
            if hasattr(self, "fed_input"):
                fed_txt = self.fed_input.text()
                if fed_txt and box.text() != fed_txt:
                    self._syncing_query = True
                    try:
                        box.setText(fed_txt)
                    finally:
                        self._syncing_query = False

    def _select_search_history(self, query: str) -> None:
        self.fed_input.setText(query)
        self._search_current_tab()

    def _remove_search_history(self, query: str) -> None:
        shared_search_history_store().remove("discover", query)
        self.search_history_bar.refresh()

    def _clear_search_history(self) -> None:
        shared_search_history_store().clear("discover")
        self.search_history_bar.refresh()

    def refresh_search_history(self) -> None:
        if hasattr(self, "search_history_bar"):
            self.search_history_bar.refresh()
        nd = self._widgets.get("netdisk")
        if nd is not None and hasattr(nd, "_refresh_history_chips"):
            try:
                nd._refresh_history_chips()
            except Exception:
                pass

    def _search_current_tab(self) -> None:
        kw = (self.fed_input.text() if hasattr(self, "fed_input") else "").strip()
        if not kw:
            if hasattr(self, "fed_input"):
                self.fed_input.setFocus()
            return
        self.search_keyword(kw, tab=self.current_tab())

    def _on_netdisk_cross_search(self, keyword: str, tab: str) -> None:
        kw = str(keyword or "").strip()
        if not kw:
            return
        if tab == "music":
            self.music_search_requested.emit(kw)
            return
        self.search_keyword(kw, tab=tab)

    def _record_ctrl_req_id(self, key: str, w: QWidget) -> None:
        ctrl = self._collection_ctrls.get(key) or getattr(w, "controller", None)
        if ctrl is not None and hasattr(ctrl, "generation"):
            self._tab_ctrl_req_ids[key] = int(getattr(ctrl, "generation", 0))
        elif hasattr(w, "_search_seq"):
            self._tab_ctrl_req_ids[key] = int(getattr(w, "_search_seq", 0))
        else:
            self._tab_ctrl_req_ids[key] = None

    def search_keyword(self, keyword: str, tab: str | None = None) -> None:
        target = tab if tab in _TAB_ORDER else (self.seg.current or "magnet")
        self.ensure_tab(target)
        w = self._widgets.get(target)
        if w is None:
            return
        kw = (keyword or "").strip()
        if not kw:
            if hasattr(self, "fed_input"):
                self.fed_input.setFocus()
            return
        # Retired magnet link contract when built-in BT is disabled
        if kw.lower().startswith("magnet:") and not bt_policy.bt_enabled():
            self._syncing_query = True
            try:
                if hasattr(self, "fed_input"):
                    self.fed_input.setText(kw)
                box = self._child_query_box(w)
                if box is not None:
                    box.setText(kw)
            finally:
                self._syncing_query = False
            self._cancel_child_requests(target)
            self.show_bt_retired_state(kw, tab=target)
            self._host.toast_requested.emit(bt_policy.BT_REMOVED_MESSAGE)
            return

        if should_record_query(kw):
            shared_search_history_store().record("discover", kw)
            if hasattr(self, "search_history_bar"):
                self.search_history_bar.refresh()
        self._last_fed_keyword = kw
        self._syncing_query = True
        try:
            if hasattr(self, "fed_input"):
                self.fed_input.setText(keyword)
            box = self._child_query_box(w)
            if box is not None:
                box.setText(keyword)
        finally:
            self._syncing_query = False

        # Cancel superseded in-flight request on this tab before minting a new generation token
        if self._is_tab_inflight(target):
            self._cancel_child_requests(target)
        tok = self._begin_tab_search(target, kw)
        if target == "music":
            self._start_cnhifi_master_lane(kw, generation=tok.generation, token=tok)
        self._launching_tabs.add(target)
        try:
            for action in ("start_search", "search"):
                fn = getattr(w, action, None)
                if callable(fn):
                    try:
                        fn()
                        self._record_ctrl_req_id(target, w)
                    except Exception as exc:
                        self.apply_search_error(target, str(exc), token=tok)
                    break
        finally:
            self._launching_tabs.discard(target)

    def _retry_current_tab(self) -> None:
        cur = self.current_tab()
        if self._tab_states.get(cur) == "interrupted" or cur in self._interrupted_tabs:
            if self.resume_interrupted_search():
                return
        kw = (
            (self.fed_input.text() if hasattr(self, "fed_input") else "").strip()
            or self._tab_keywords.get(cur)
            or self._last_fed_keyword
        )
        w = self._widgets.get(cur)
        if w is not None and not kw:
            box = self._child_query_box(w)
            if box is not None:
                kw = box.text().strip()
        if kw:
            self.search_keyword(kw, tab=cur)

    def search_all_tabs(self, keyword: str) -> None:
        """Broadcast one keyword across Magnet, Netdisk and Ebooks tabs simultaneously."""
        kw = (keyword or "").strip()
        if not kw:
            if hasattr(self, "fed_input"):
                self.fed_input.setFocus()
            return
        if kw.lower().startswith("magnet:") and not bt_policy.bt_enabled():
            self.ensure_tab("magnet")
            self._syncing_query = True
            try:
                if hasattr(self, "fed_input"):
                    self.fed_input.setText(kw)
            finally:
                self._syncing_query = False
            self.show_bt_retired_state(kw, tab="magnet")
            self._host.toast_requested.emit(bt_policy.BT_REMOVED_MESSAGE)
            return

        if should_record_query(kw):
            shared_search_history_store().record("discover", kw)
            if hasattr(self, "search_history_bar"):
                self.search_history_bar.refresh()
        self._search_generation += 1
        batch_gen = self._search_generation
        self._last_fed_keyword = kw
        self._syncing_query = True
        try:
            if hasattr(self, "fed_input") and self.fed_input.text() != kw:
                self.fed_input.setText(kw)
        finally:
            self._syncing_query = False

        active_order = tuple(
            k for k in _TAB_ORDER if k in self._visible_tabs or (self._built.get(k) and k in self._widgets)
        )
        cur = self.current_tab()
        for k in active_order:
            idx = _TAB_ORDER.index(k)
            if not self._built.get(k):
                self._built[k] = True
                self._init_subview(k, idx)
            if self._is_tab_inflight(k):
                self._cancel_child_requests(k)
            tok = self._begin_tab_search(k, kw, generation=batch_gen, keep_count_zero=True)
            if k == "music":
                self._start_cnhifi_master_lane(kw, generation=tok.generation, token=tok)
            w = self._widgets.get(k)
            if w is None:
                continue
            box = self._child_query_box(w)
            if box is not None:
                self._syncing_query = True
                try:
                    box.setText(kw)
                finally:
                    self._syncing_query = False
            self._launching_tabs.add(k)
            try:
                for action in ("start_search", "search"):
                    fn = getattr(w, action, None)
                    if callable(fn):
                        try:
                            fn()
                            self._record_ctrl_req_id(k, w)
                        except Exception as exc:
                            self.apply_search_error(k, str(exc), token=tok)
                        break
            finally:
                self._launching_tabs.discard(k)
        if cur in self._visible_tabs:
            self.seg.set_current(cur, emit=False)
        if hasattr(self, "retry_search_btn"):
            self.retry_search_btn.setVisible(self._tab_states.get(cur) in ("error", "interrupted"))
        self._refresh_proxy_hint()
        self._refresh_tab_state_strip()
        self._host.toast_requested.emit(f"正在搜索磁力、网盘和电子书：{kw[:24]}")

    def _sync_tab_badge(self, key: str) -> None:
        base = self._base_tab_labels.get(key)
        if not base:
            return
        state = self._tab_states.get(key, "idle")
        if key in self._visible_tabs:
            if state == "searching":
                self.seg.set_label(key, f"{base} · 搜索中…")
            elif state == "error":
                self.seg.set_label(key, f"{base} · 失败")
            elif state == "interrupted":
                self.seg.set_label(key, f"{base} · 已中断")
            elif state == "bt_retired":
                self.seg.set_label(key, f"{base} · 未开启")
            elif state == "empty":
                self.seg.set_label(key, f"{base} (0)")
            else:
                count = self._tab_counts.get(key)
                disp_map = getattr(self, "_display_counts", None)
                shown_count = disp_map.get(key, count) if (isinstance(disp_map, dict) and count is not None) else count
                self.seg.set_label(key, base if shown_count is None else f"{base} ({int(shown_count)})")
        if hasattr(self, "retry_search_btn") and self.current_tab() == key:
            self.retry_search_btn.setVisible(state in ("error", "interrupted"))

    def _on_count_frame(self, now: float) -> None:
        if not motion_enabled(self) or not getattr(self, "_display_counts", None):
            clk = getattr(self, "_count_clock", None)
            if clk is not None:
                clk.set_active(False)
            return
        animating = False
        for k, target in list(self._tab_counts.items()):
            if target is None or self._tab_states.get(k) != "ok":
                continue
            cur = float(self._display_counts.get(k, target))
            tgt = float(int(target))
            if abs(tgt - cur) < 0.6:
                self._display_counts[k] = int(target)
                self._sync_tab_badge(k)
            else:
                animating = True
                nxt = cur + (tgt - cur) * 0.28
                self._display_counts[k] = nxt
                self._sync_tab_badge(k)
        if not animating:
            clk = getattr(self, "_count_clock", None)
            if clk is not None:
                clk.set_active(False)

    def _update_tab_count(self, key: str, count: int | None) -> None:
        if key not in self._base_tab_labels:
            return
        prev = self._tab_counts.get(key)
        self._tab_counts[key] = count
        if not hasattr(self, "_display_counts"):
            self._display_counts: dict[str, float] = {}
        if count is None:
            self._tab_states[key] = "idle"
            self._tab_errors[key] = ""
            self._display_counts.pop(key, None)
        else:
            target_i = int(count)
            self._tab_errors[key] = ""
            if target_i == 0 and self._tab_has_searched.get(key, False):
                self._tab_states[key] = "empty"
                self._display_counts[key] = 0.0
            else:
                self._tab_states[key] = "ok"
                if motion_enabled(self) and abs(target_i - int(prev or 0)) >= 2:
                    self._display_counts[key] = float(prev or 0)
                    if not hasattr(self, "_count_clock"):
                        self._count_clock = bind_frame_clock(self, self._on_count_frame)
                    self._count_clock.set_active(True)
                else:
                    self._display_counts[key] = float(target_i)
        self._sync_tab_badge(key)
        self._refresh_proxy_hint()
        if self.current_tab() == key:
            self._refresh_tab_state_strip()

    def _on_tab_changed(self, key: str) -> None:
        self._current_tab_key = key if key in _TAB_ORDER else "magnet"
        idx = _TAB_ORDER.index(self._current_tab_key)
        self.stack.setCurrentIndex(idx)
        labels = {
            "magnet": "磁力源",
            "netdisk": "网盘源",
            "music": "音源",
            "ebooks": "书源",
        }
        if hasattr(self, "src_btn"):
            self.src_btn.setText(labels.get(self._current_tab_key, "来源管理"))
        if hasattr(self, "retry_search_btn"):
            self.retry_search_btn.setVisible(self._tab_states.get(self._current_tab_key) in ("error", "interrupted"))
        self._refresh_proxy_hint()
        if not self._built.get(self._current_tab_key):
            self._built[self._current_tab_key] = True
            self._init_subview(self._current_tab_key, idx)
        self._sync_active_child_query(self._current_tab_key)
        self._refresh_tab_state_strip()
        self._refresh_music_hifi_bar()
        self.music_state_changed.emit()

    def current_tab(self) -> str:
        return getattr(self, "_current_tab_key", None) or self.seg.current or "magnet"

    def music_workspace(self):
        return self._widgets.get("music")

    def _open_active_sources(self) -> None:
        cur = self.current_tab()
        if cur == "magnet":
            w = self._widgets.get("magnet")
            if w is not None:
                for meth in ("open_sources_dialog", "_open_sources", "manage_sources"):
                    fn = getattr(w, meth, None)
                    if callable(fn):
                        fn()
                        return
                btn = getattr(w, "sources_button", None)
                if btn is not None and hasattr(btn, "click"):
                    btn.click()
                    return
            self._host.toast_requested.emit("请在磁力搜索页点击「管理源」配置资源库与 Torznab/RSS")
            return
        if cur == "netdisk":
            w = self._widgets.get("netdisk")
            if w is not None and hasattr(w, "open_sources_dialog"):
                w.open_sources_dialog()
            return
        self._open_collection_sources(cur)

    def _init_subview(self, key: str, idx: int) -> None:
        container = self.stack.widget(idx)
        lay = container.layout()
        while lay.count():
            it = lay.takeAt(0)
            w_old = it.widget()
            if w_old is not None:
                for meth in ("shutdown", "close_workspace"):
                    fn = getattr(w_old, meth, None)
                    if callable(fn):
                        try:
                            fn()
                        except Exception:
                            pass
                if self._widgets.get(key) is w_old:
                    self._widgets.pop(key, None)
                w_old.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
                w_old.hide()
                w_old.deleteLater()
        try:
            if key == "magnet":
                w = self._create_magnet_widget(container)
            elif key == "netdisk":
                w = self._create_netdisk_widget(container)
            elif key == "music":
                w = self._create_collection_widget("music", container)
            else:
                w = self._create_collection_widget("ebooks", container)
            lay.addWidget(w, 1)
            self._widgets[key] = w
            if key in self._visible_tabs:
                self._collapse_embedded_search_chrome(key, w)
        except Exception as exc:
            err = QLabel(f"模块初始化失败：{exc}", container)
            err.setAlignment(Qt.AlignCenter)
            err.setProperty("role", "muted")
            lay.addWidget(err)

    def _proxy_manager_obj(self):
        return self._host.proxy_manager()

    # ------------------------------------------------------------------ child widget creation & callbacks
    def _on_magnet_model_changed(self, w: QWidget) -> None:
        if self._closed or "magnet" in self._launching_tabs:
            return
        if not self.is_search_current("magnet"):
            return
        model = getattr(w, "model", None)
        if model is None:
            return
        count = model.rowCount()
        ctrl_state = getattr(getattr(w, "controller", None), "state", "")
        if count == 0 and (
            ctrl_state == "searching"
            or self._tab_states.get("magnet") in ("error", "interrupted", "bt_retired")
            or not self._tab_has_searched.get("magnet")
        ):
            return
        self._update_tab_count("magnet", count)

    def _on_magnet_controller_changed(self, snapshot, w: QWidget) -> None:
        if self._closed or not isinstance(snapshot, dict):
            return
        if not self.is_search_current("magnet", keyword=snapshot.get("keyword") or None):
            return
        snap_gen = snapshot.get("generation")
        rec_gen = self._tab_ctrl_req_ids.get("magnet")
        if isinstance(snap_gen, int) and rec_gen is not None and snap_gen < rec_gen:
            return
        state = str(snapshot.get("state") or "")
        sources = snapshot.get("sources") or {}
        if state == "searching" and isinstance(sources, dict) and sources:
            total_m = len(sources)
            done_m = sum(
                1
                for v in sources.values()
                if isinstance(v, dict) and str(v.get("state") or "") in ("finished", "fault", "cancelled", "skipped")
            )
            model = getattr(w, "model", None)
            shown_m = model.rowCount() if model is not None else len(snapshot.get("hits") or ())
            if done_m > 0:
                self._tab_stream_progress["magnet"] = (done_m, total_m, shown_m)
                if shown_m > 0:
                    self._update_tab_count("magnet", shown_m)
                elif self.current_tab() == "magnet":
                    self._refresh_tab_state_strip()
        elif state == "fault":
            err = str(snapshot.get("filter_error") or "资源搜索进程异常，请重试")
            self._mark_tab_error("magnet", err)
        elif state == "finished" and not snapshot.get("hits"):
            errs = [str(v.get("error") or "").strip() for v in sources.values() if isinstance(v, dict) and v.get("error")]
            any_ok = any(isinstance(v, dict) and v.get("state") == "finished" for v in sources.values())
            if errs and not any_ok:
                self._mark_tab_error("magnet", errs[0])

    def _on_magnet_search_status(self, status: str, w: QWidget) -> None:
        if self._closed:
            return
        if status == "searching":
            if "magnet" not in self._launching_tabs:
                kw = w.keyword.text().strip() if hasattr(w, "keyword") else ""
                self._begin_tab_search("magnet", kw)
            return
        if not self.is_search_current("magnet"):
            return
        if status == "failed":
            src_states = getattr(w, "_source_states", {}) or {}
            err = next(
                (str(v.get("error") or "").strip() for v in src_states.values() if isinstance(v, dict) and v.get("error")),
                "磁力搜索源请求失败，可重试或检查网络/代理设置",
            )
            self._mark_tab_error("magnet", err)
        elif status in ("ready", "partial"):
            model = getattr(w, "model", None)
            count = model.rowCount() if model is not None else 0
            self._update_tab_count("magnet", count)

    def _create_magnet_widget(self, parent: QWidget) -> QWidget:
        from ...core.resource_rules import load_builtin_catalog
        from ...core.resource_store import ResourceStore
        from ..resource_search_controller import ResourceSearchController
        from ..resource_search_dialog import ResourceSearchWidget, reconcile_resource_sources, resource_catalog_state

        store = ResourceStore()
        try:
            saved, prov = resource_catalog_state(store)
            sources, _omitted = reconcile_resource_sources(load_builtin_catalog().sources, saved, prov)
        except Exception:
            sources = load_builtin_catalog().sources
        self._proxy_manager_obj()
        ctrl = ResourceSearchController(sources, parent=parent, proxy_provider=lambda: self._proxy_manager_obj().acquire())
        self._controllers.append(ctrl)
        w = ResourceSearchWidget(parent, store=store, controller=ctrl, embedded_in_discover=True)
        w.proxy_requested.connect(self.open_proxy_manager)
        w.download_requested.connect(self._on_magnet_download)
        w.external_open_selected.connect(self._on_magnet_external)
        if hasattr(w, "search_status"):
            w.search_status.connect(lambda st, wk=w: self._on_magnet_search_status(st, wk))
        if hasattr(ctrl, "changed"):
            ctrl.changed.connect(lambda snap, wk=w: self._on_magnet_controller_changed(snap, wk))
        if hasattr(w, "model") and w.model is not None:
            w.model.modelReset.connect(lambda wk=w: self._on_magnet_model_changed(wk))
            w.model.rowsInserted.connect(lambda _p, _a, _b, wk=w: self._on_magnet_model_changed(wk))
            w.model.rowsRemoved.connect(lambda _p, _a, _b, wk=w: self._on_magnet_model_changed(wk))
        return w

    def _on_netdisk_stream_progress(self, done_n: int, total_n: int, found_n: int, wk: QWidget) -> None:
        if self._closed or "netdisk" in self._launching_tabs:
            return
        kw = wk.keyword.text().strip() if hasattr(wk, "keyword") else None
        if not self.is_search_current("netdisk", keyword=kw or None):
            return
        self._tab_stream_progress["netdisk"] = (int(done_n), int(total_n), int(found_n))
        if found_n > 0:
            self._update_tab_count("netdisk", int(found_n))
        elif self.current_tab() == "netdisk" and self._tab_states.get("netdisk") == "searching":
            self._refresh_tab_state_strip()

    def _on_netdisk_results_updated(self, count: int, wk: QWidget) -> None:
        if self._closed or "netdisk" in self._launching_tabs:
            return
        kw = wk.keyword.text().strip() if hasattr(wk, "keyword") else None
        if not self.is_search_current("netdisk", keyword=kw or None):
            return
        if count == 0 and (
            getattr(wk, "_search_worker", None) is not None
            or self._tab_states.get("netdisk") in ("error", "interrupted")
            or (not self._tab_has_searched.get("netdisk") and not getattr(wk, "_has_searched", False))
        ):
            return
        self._update_tab_count("netdisk", count)

    def _on_netdisk_search_status(self, status: str, wk: QWidget) -> None:
        if self._closed:
            return
        kw = wk.keyword.text().strip() if hasattr(wk, "keyword") else ""
        if status == "searching":
            if "netdisk" not in self._launching_tabs:
                self._begin_tab_search("netdisk", kw)
            return
        if not self.is_search_current("netdisk", keyword=kw or None):
            return
        if status == "failed":
            msg = wk.status_lbl.text().strip() if hasattr(wk, "status_lbl") else ""
            self._mark_tab_error("netdisk", msg or "网盘搜索失败，可重试或检查网络/代理设置")
        elif status == "partial":
            count = wk.table.rowCount() if hasattr(wk, "table") else 0
            if count > 0:
                self._update_tab_count("netdisk", count)
        elif status == "ready":
            count = wk.table.rowCount() if hasattr(wk, "table") else 0
            self._update_tab_count("netdisk", count)

    def _create_netdisk_widget(self, parent: QWidget) -> QWidget:
        from ...core.netdisk_search_store import NetdiskSourceStore
        from .netdisk_search_widget import NetdiskSearchWidget

        store = NetdiskSourceStore(_settings.app_dir())
        w = NetdiskSearchWidget(
            parent,
            store=store,
            proxy_provider=lambda: self._proxy_manager_obj().acquire(),
            sites_proxy_provider=lambda: self._host.s.proxy_for("sites"),
            embedded_in_discover=True,
        )
        w.download_requested.connect(self._on_netdisk_download)
        w.pick_files_requested.connect(self._on_netdisk_pick_files)
        w.open_in_sniff_requested.connect(self.open_in_sniff_requested)
        w.open_in_sniff_with_code.connect(self.open_in_sniff_with_code)
        w.inspect_group_requested.connect(self._open_netdisk_group_drawer)
        w.proxy_requested.connect(self.open_proxy_manager)
        w.login_requested.connect(self.open_accounts_requested)
        w.cross_search_requested.connect(self._on_netdisk_cross_search)
        w.results_updated.connect(lambda n, wk=w: self._on_netdisk_results_updated(n, wk))
        if hasattr(w, "stream_progress"):
            w.stream_progress.connect(
                lambda done_n, total_n, found_n, wk=w: self._on_netdisk_stream_progress(done_n, total_n, found_n, wk)
            )
        if hasattr(w, "search_status"):
            w.search_status.connect(lambda st, wk=w: self._on_netdisk_search_status(st, wk))
        w.status_message.connect(lambda msg: self._host.toast_requested.emit(msg))
        return w

    def _open_netdisk_group_drawer(self, grp) -> None:
        from ...core.netdisk_search_models import LOGIN_FREE_PLATFORMS
        from .theme import mono_font
        from .widgets import StatusBadge

        panel = QWidget()
        lay = QVBoxLayout(panel)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)

        head_lbl = QLabel(str(getattr(grp, "title", "") or "同组多网盘镜像"), panel)
        head_lbl.setProperty("role", "section")
        head_lbl.setWordWrap(True)
        lay.addWidget(head_lbl)

        for hit in getattr(grp, "hits", ()):
            card = StudioCard(panel, padding=(12, 10, 12, 10), spacing=6)
            cl = card.body_layout()
            top = QHBoxLayout()
            is_free = hit.platform in LOGIN_FREE_PLATFORMS
            top.addWidget(StatusBadge(hit.platform_label + (" · 免登" if is_free else ""), "ok" if is_free else "accent", card))
            if hit.password:
                pl = QLabel(f"提取码 {hit.password}", card)
                pl.setFont(mono_font(8.8, bold=True))
                top.addWidget(pl)
            top.addStretch(1)
            src_l = QLabel(hit.source_name, card)
            src_l.setProperty("role", "muted")
            top.addWidget(src_l)
            cl.addLayout(top)

            url_l = QLabel(hit.url, card)
            url_l.setProperty("role", "muted")
            url_l.setWordWrap(True)
            cl.addWidget(url_l)

            row = QHBoxLayout()
            dl_b = QPushButton("下载此镜像", card)
            dl_b.setProperty("tier", "primary")
            dl_b.clicked.connect(lambda _c=False, h=hit: self._on_netdisk_download((h,)))
            cp_b = QPushButton("复制链+码", card)
            cp_b.clicked.connect(
                lambda _c=False, h=hit: (
                    QApplication.clipboard().setText(h.admit_line()),
                    self._host.toast_requested.emit("已复制该镜像链接与提取码"),
                )
            )
            sn_b = QPushButton("工坊打开", card)
            sn_b.setProperty("tier", "ghost")
            sn_b.clicked.connect(lambda _c=False, h=hit: self._open_netdisk_hit_in_workshop(h))
            row.addWidget(dl_b)
            row.addWidget(cp_b)
            row.addWidget(sn_b)
            row.addStretch(1)
            cl.addLayout(row)
            lay.addWidget(card)
        self.inspect_requested.emit(f"同组网盘镜像对比（{len(getattr(grp, 'hits', ()))} 链）", panel)

    def _open_netdisk_hit_in_workshop(self, hit) -> None:
        from .netdisk_search_widget import _normalize_hit_for_handoff

        norm = _normalize_hit_for_handoff(hit)
        if norm.password:
            cb = QApplication.clipboard()
            if cb is not None:
                cb.setText(norm.password)
            self._host.toast_requested.emit(f"已复制提取码 {norm.password}")
        self.open_in_sniff_with_code.emit(norm.url, norm.password)

    def _on_netdisk_pick_files(self, hit) -> None:
        from PySide6.QtWidgets import QDialog
        from .share_picker_dialog import ShareFilePickerDialog

        if hit is None:
            return
        dlg = ShareFilePickerDialog(
            hit.url,
            hit.password or "",
            proxy=self._host.s.proxy_for(hit.platform or "sites"),
            cookie_spec=self._host.s.cookie_spec(hit.platform),
            parent=self,
        )
        accepted = dlg.exec() == QDialog.Accepted
        fids = dlg.selected_fids() if accepted else []
        dlg.deleteLater()
        if not accepted or not fids:
            return
        receipt = self._admit_netdisk_hit_receipt(hit, selected_fids=fids)
        self._last_admission_receipt = receipt
        if receipt.added:
            self._host.toast_requested.emit(f"已加入下载：{len(fids)} 个网盘文件")
            self.submitted.emit()
        elif receipt.blocked:
            self._host.toast_requested.emit(bt_policy.BT_REMOVED_MESSAGE)
        elif receipt.duplicates:
            self._host.toast_requested.emit("所选网盘文件已在下载队列中")
        elif receipt.errors:
            self._host.toast_requested.emit(f"未能加入下载：{receipt.errors[0]}")
        self._show_admission_results(receipt)

    def _show_admission_results(self, rows_or_receipt: list[AdmissionRow] | AdmissionReceipt) -> None:
        if isinstance(rows_or_receipt, AdmissionReceipt):
            if not rows_or_receipt.rows:
                return
            panel = AdmissionResults(rows_or_receipt, self)
        else:
            if not rows_or_receipt:
                return
            panel = AdmissionResults(rows_or_receipt, self)
        panel.locate_requested.connect(self.locate_task_requested)
        self.inspect_requested.emit("逐项入队结果", panel)

    def _admit_netdisk_hit_receipt(self, hit, *, selected_fids=None) -> AdmissionReceipt:
        from ...core.netdisk_search_models import NETDISK_LABELS, VALIDITY_EXPIRED
        from ...engines.netdisk import pwd_from_query

        s = self._host.s
        label = NETDISK_LABELS.get(hit.platform, "网盘")
        title = hit.title if hit.title and hit.title != hit.url else f"{label}分享"
        raw_url = str(getattr(hit, "url", "") or "").strip()
        if raw_url.lower().startswith("magnet:") and not bt_policy.bt_enabled():
            return build_host_admission_receipt(
                title,
                (0, 0, [bt_policy.BT_REMOVED_MESSAGE]),
                url=raw_url,
                platform_label=label,
            )
        if hit.validity == VALIDITY_EXPIRED:
            msg = "分享已失效，请选择其他来源。"
            return AdmissionReceipt(
                added=0,
                duplicates=0,
                blocked=0,
                errors=(msg,),
                rows=(AdmissionRow(title, "失败", msg, category="error"),),
            )
        if ("需要提取码" in hit.validity_reason or "缺少提取码" in hit.validity_reason) and not (
            hit.password or pwd_from_query(hit.url)
        ):
            msg = "输入提取码后重新提交"
            return AdmissionReceipt(
                added=0,
                duplicates=0,
                blocked=0,
                errors=(msg,),
                rows=(AdmissionRow(title, "需提取码", msg, category="handoff"),),
            )

        from ...core import cookies as _ck
        from ...core import platforms as PF
        from ...core.platform_groups import CORE_LOGIN_NETDISK_KEYS, LOGIN_PROMPT_NETDISK_KEYS

        needs_login = (
            hit.platform in CORE_LOGIN_NETDISK_KEYS
            or (hit.platform in LOGIN_PROMPT_NETDISK_KEYS and PF.is_known(hit.platform) and PF.info(hit.platform).login)
        )
        has_login = bool(s.cookie_spec(hit.platform)) or (
            s.cookie_choice(hit.platform).mode != "none" and _ck.has_token_login(hit.platform)
        )

        admissions: list = []
        try:
            raw_res = self._host.admit_text(
                hit.admit_line(),
                images=True,
                videos=True,
                audios=True,
                documents=True,
                captions=bool(s.captions),
                selected_fids=selected_fids,
                admissions=admissions,
            )
        except (ValueError, TypeError, RuntimeError, OSError):
            msg = "无法处理该分享，请检查链接后重新提交。"
            return AdmissionReceipt(
                added=0,
                duplicates=0,
                blocked=0,
                errors=(msg,),
                rows=(AdmissionRow(title, "失败", msg, category="error"),),
            )
        return build_host_admission_receipt(
            title,
            raw_res,
            admissions=admissions,
            url=raw_url,
            platform_label=label,
            needs_login=needs_login,
            has_login=has_login,
        )

    def _admit_netdisk_hit(self, hit, *, selected_fids=None) -> tuple[AdmissionRow, bool]:
        receipt = self._admit_netdisk_hit_receipt(hit, selected_fids=selected_fids)
        row = receipt.rows[0] if receipt.rows else AdmissionRow(getattr(hit, "title", "网盘分享"), "失败", category="error")
        return row, bool(receipt.added > 0)

    def _on_netdisk_download(self, hits) -> None:
        hits = tuple(hits or ())
        if not hits:
            return
        receipts: list[AdmissionReceipt] = []
        for hit in hits:
            if hit.platform == "xunlei" and hit.validity != "expired":
                def open_in_workshop(h=hit):
                    from .netdisk_search_widget import _normalize_hit_for_handoff

                    norm = _normalize_hit_for_handoff(h)
                    clipboard = QApplication.clipboard()
                    if clipboard is not None:
                        clipboard.setText(norm.password or norm.url)
                    if norm.password:
                        self._host.toast_requested.emit(f"已复制提取码 {norm.password}")
                    self.open_in_sniff_with_code.emit(norm.url, norm.password)

                title = hit.title if hit.title and hit.title != hit.url else "迅雷云盘分享"
                if len(hits) == 1:
                    open_in_workshop()
                    row = AdmissionRow(title, "已转交工坊", "请在网页内开始下载。", category="handoff")
                else:
                    row = AdmissionRow(title, "需在工坊打开", "在网页内开始下载。", action=open_in_workshop, category="handoff")
                receipts.append(AdmissionReceipt(rows=(row,)))
                continue
            receipts.append(self._admit_netdisk_hit_receipt(hit))

        batch = aggregate_receipts(receipts)
        self._last_admission_receipt = batch
        if batch.added > 0:
            notes: list[str] = []
            if batch.duplicates:
                notes.append(f"{batch.duplicates} 条已在队列")
            if batch.blocked:
                notes.append(f"{batch.blocked} 条未启用BT")
            non_bt_errs = [e for e in batch.errors if bt_policy.BT_REMOVED_MESSAGE not in e]
            if non_bt_errs:
                notes.append(f"{len(non_bt_errs)} 条失败")
            suffix = f"（{'，'.join(notes)}）" if notes else ""
            self._host.toast_requested.emit(f"已加入 {batch.added} 条网盘资源下载{suffix}")
            self.submitted.emit()
        elif batch.blocked > 0:
            self._host.toast_requested.emit(bt_policy.BT_REMOVED_MESSAGE)
        elif batch.duplicates > 0:
            self._host.toast_requested.emit(f"{batch.duplicates} 条所选网盘资源已在下载队列中")
        elif batch.errors:
            self._host.toast_requested.emit(f"未能加入下载：{batch.errors[0]}")
        self._show_admission_results(batch)

    def _filtered_inventory(self, kind: str, store):
        try:
            loaded = list(store.load())
            if not loaded:
                return None
            out = []
            for row in loaded:
                if not isinstance(row, dict) or row.get("kind") != kind:
                    continue
                if row.get("deleted") or row.get("status") != "ready":
                    continue
                out.append(row)
            return tuple(out) if out else None
        except Exception:
            return None

    def _create_collection_widget(self, kind: str, parent: QWidget) -> QWidget:
        from ...core.aggregation_sources import SourceRegistry, SourceStore
        from ..aggregation_controller import AggregationController

        store = SourceStore(_settings.app_dir())
        inventory = self._filtered_inventory(kind, store)
        registry = SourceRegistry(kind, sources=inventory)
        proxy = self._host.s.proxy_for("sites")
        ctrl = AggregationController(
            kind,
            registry=registry,
            proxy=proxy,
            parent=parent,
            timeout=45 if kind == "music" else 25,
        )
        self._controllers.append(ctrl)
        self._collection_stores[kind] = store
        self._collection_ctrls[kind] = ctrl
        self._collection_proxies[kind] = proxy

        if kind == "music":
            from ..music_workspace import MusicWorkspace
            cls = MusicWorkspace
        else:
            from ..ebook_workspace import EbookWorkspace
            cls = EbookWorkspace

        w = cls(
            parent,
            controller=ctrl,
            confirm_downloads=lambda sel: True,
            connection_presets=(),
            embedded_in_discover=True,
        )
        w.download_requested.connect(lambda sel, k=kind: self._on_collection_download(k, sel))
        w.status_message.connect(lambda msg: self._host.toast_requested.emit(msg))
        w.manage_sources_requested.connect(lambda k=kind: self._open_collection_sources(k))
        if kind == "music" and hasattr(w, "player") and hasattr(w.player, "track_state_changed"):
            w.player.track_state_changed.connect(self.music_state_changed)
        if kind == "music" and hasattr(w, "cnhifi_account_requested"):
            w.cnhifi_account_requested.connect(self._open_cnhifi_login)
        if kind == "music" and hasattr(w, "netdisk_handoff_requested"):
            w.netdisk_handoff_requested.connect(
                lambda it, opt, pick=False: self._on_collection_netdisk_handoff(it, opt, pick_files=bool(pick))
            )
        if kind == "music" and hasattr(w, "netdisk_lossless_search_requested"):
            w.netdisk_lossless_search_requested.connect(
                lambda kw: self.search_keyword(kw, tab="netdisk")
            )
        if kind == "music" and hasattr(w, "results_updated"):
            w.results_updated.connect(lambda _n, wk=w: self._on_music_workspace_results_updated(wk))
        if kind == "music" and hasattr(w, "search_status"):
            w.search_status.connect(lambda st, wk=w: self._on_music_workspace_search_status(st, wk))
        if kind == "ebooks" and hasattr(w, "zlib_account_requested"):
            w.zlib_account_requested.connect(self._open_zlib_login)
        if kind == "ebooks" and hasattr(w, "open_ebook_reader_requested"):
            w.open_ebook_reader_requested.connect(self._open_ebook_reader)
        self._bind_collection_controller_signals(kind, w, ctrl)
        return w

    def refresh_contexts(self, *, reload_sources: bool = False, kinds: tuple[str, ...] = ("music", "ebooks")) -> None:
        """Update music/ebook aggregation controllers and workspaces after source or proxy changes."""
        from ...core.aggregation_sources import SourceRegistry, SourceStore

        proxy = self._host.s.proxy_for("sites")
        for kind in kinds:
            ctrl = self._collection_ctrls.get(kind)
            widget = self._widgets.get(kind)
            if ctrl is None or widget is None:
                continue
            if not reload_sources and proxy == self._collection_proxies.get(kind):
                continue
            store = self._collection_stores.get(kind) or SourceStore(_settings.app_dir())
            try:
                registry = (
                    SourceRegistry(kind, sources=self._filtered_inventory(kind, store))
                    if reload_sources
                    else ctrl.registry
                )
                ctrl.update_context(registry=registry, proxy=proxy)
                self._collection_proxies[kind] = proxy
                if hasattr(widget, "reset_context"):
                    widget.reset_context()
            except Exception as exc:
                self._host.toast_requested.emit(f"刷新来源上下文失败：{exc}")

    def _on_magnet_download(self, hits, cap_kib: int = 256) -> None:
        from .. import bt_notice
        from ..resource_download_controller import admit_hits

        hits = tuple(hits or ())
        if not hits:
            return
        if not bt_policy.bt_enabled():
            receipt = receipt_from_magnet_summary(
                {"status": "refused", "reason": bt_policy.BT_REMOVED_MESSAGE},
                hits,
            )
            self._last_admission_receipt = receipt
            first_magnet = next((str(getattr(h, "magnet", "") or "") for h in hits if getattr(h, "magnet", "")), "")
            self.show_bt_retired_state(first_magnet, tab="magnet")
            self._host.toast_requested.emit(bt_policy.BT_REMOVED_MESSAGE)
            return
        if bt_notice.need_notice(self._host.s):
            choice = bt_notice.ask_notice(self, self._host.s)
            if choice == bt_notice.SETTINGS:
                self.open_bt_settings.emit()
                return
            if choice != bt_notice.GO:
                return
        summary = admit_hits(
            self._host.sched,
            self._host.s,
            hits,
            cap_kib=cap_kib,
            intent_id="studio:res:" + uuid.uuid4().hex[:10],
        )
        receipt = receipt_from_magnet_summary(summary, hits)
        self._last_admission_receipt = receipt
        added = receipt.added
        already = receipt.duplicates
        busy = int(summary.get("busy") or 0)
        invalid = int(summary.get("invalid") or 0)
        if summary.get("status") == "ok" and added > 0:
            self._host._tasks_dirty = True
            self._host.tasks_updated.emit()
            notes = []
            if already:
                notes.append(f"{already} 条已在队列")
            if busy:
                notes.append(f"{busy} 条同名进行中")
            if invalid:
                notes.append(f"{invalid} 条无有效磁链")
            suffix = f"（{'，'.join(notes)}）" if notes else ""
            self._host.toast_requested.emit(f"已加入 {added} 条 BT 资源下载{suffix}")
            self.submitted.emit()
        else:
            parts = []
            if already:
                parts.append(f"{already} 条已在下载队列中")
            if busy:
                parts.append(f"{busy} 条另有同名任务进行中")
            if invalid:
                parts.append(f"{invalid} 条尚无有效磁链哈希（请先点“补全来源磁链”）")
            msg = summary.get("reason") or "；".join(parts) or "未能加入下载"
            self._host.toast_requested.emit(msg)

    def _on_magnet_external(self, hit) -> None:
        from ...core.resource_handoff import open_external
        magnet = getattr(hit, "magnet", "")
        if not magnet:
            self._host.toast_requested.emit("选中结果尚无有效磁链")
            return
        err = open_external(magnet)
        self._host.toast_requested.emit(f"外部打开失败：{err}" if err else "已交给系统默认 BT 客户端")

    def _on_collection_download(self, kind: str, selection) -> None:
        proxy = self._host.s.proxy_for("sites")
        opts = TaskOptions(
            images=False,
            videos=False,
            audios=(kind == "music"),
            documents=(kind == "ebooks"),
            max_items=1,
            min_free_mb=int(self._host.s.reserve_gb() * 1024),
        )
        opts.date_from = opts.date_to = None
        opts.max_height = 0
        opts.media = {}
        added = 0
        already = 0
        errs: list[str] = []
        rows: list[AdmissionRow] = []
        for pair in selection or ():
            if not isinstance(pair, (tuple, list)) or len(pair) != 2:
                continue
            item, opt = pair
            if not isinstance(item, CatalogItem) or not isinstance(opt, DownloadOption):
                continue
            try:
                spec = create_collection_spec(
                    item,
                    opt,
                    str(self._host.s.out_dir),
                    selected=True,
                    lossless_only=bool(opt.quality and opt.quality.lossless),
                    options=opts,
                    proxy=proxy,
                )
                res = self._host.sched.admit(spec, intent_id=f"studio:{kind}")
                tid = str(getattr(res, "task_id", "") or "")
                if res.created:
                    added += 1
                    rows.append(AdmissionRow(item.title, "已入队", task_id=tid, category="added"))
                else:
                    already += 1
                    rows.append(AdmissionRow(item.title, "已在队列", "任务已在下载队列中", task_id=tid, category="duplicate"))
            except Exception as exc:
                msg = str(exc)
                errs.append(msg)
                rows.append(AdmissionRow(item.title, "失败", msg, category="error"))
                continue
        self._last_admission_receipt = AdmissionReceipt(
            added=added,
            duplicates=already,
            blocked=0,
            errors=tuple(errs),
            rows=tuple(rows),
        )
        if added:
            self._host._tasks_dirty = True
            self._host.tasks_updated.emit()
            note = f"（{already} 个已在队列）" if already else ""
            self._host.toast_requested.emit(f"已加入 {added} 个下载任务{note}")
            self.submitted.emit()
        elif already:
            self._host.toast_requested.emit(f"{already} 个所选资源已在下载队列中")
        elif errs:
            self._host.toast_requested.emit(f"未能加入下载：{errs[0]}")

    def open_proxy_manager(self) -> None:
        from ..proxy_manager_dialog import ProxyManagerDialog
        dlg = ProxyManagerDialog(self, manager=self._proxy_manager_obj())
        dlg.exec()
        dlg.deleteLater()

    def _open_collection_sources(self, kind: str | None = None) -> None:
        from ...core.aggregation_sources import SourceStore
        from ..aggregation_sources_dialog import AggregationSourcesDialog

        k = kind if kind in ("music", "ebooks") else (self.seg.current if self.seg.current in ("music", "ebooks") else "music")
        store = self._collection_stores.get(k) or SourceStore(_settings.app_dir())
        common = dict(kind=k, store=store, proxy=self._host.s.proxy_for("sites"))
        try:
            dlg = AggregationSourcesDialog(self, restrict_music_to_qing=False, **common)
        except TypeError as exc:
            if "restrict_music_to_qing" not in str(exc):
                raise
            dlg = AggregationSourcesDialog(self, **common)
        zlib_requested = []
        if hasattr(dlg, "zlib_login_requested"):
            dlg.zlib_login_requested.connect(lambda: zlib_requested.append(True))
        accepted = dlg.exec()
        if hasattr(dlg, "shutdown"):
            try:
                dlg.shutdown()
            except Exception:
                pass
        dlg.deleteLater()
        if zlib_requested:
            self._open_zlib_login()
        if accepted:
            self.refresh_contexts(reload_sources=True, kinds=(k,))

    def _open_ebook_reader(self, keyword: str = "") -> None:
        win = self.window()
        if win is None or not hasattr(win, "switch_workspace"):
            return
        win.switch_workspace("ebook", target_page="ebook_discover")
        kw = str(keyword or "").strip()
        if kw and hasattr(win, "page_ebook"):
            ebook_page = win.page_ebook
            if ebook_page is not None and hasattr(ebook_page, "search_books"):
                ebook_page.search_books(kw)

    def _open_zlib_login(self) -> None:
        from ..zlib_login_dialog import ZlibLoginDialog
        dlg = ZlibLoginDialog(self, proxy=self._host.s.proxy_for("sites"))
        dlg.exec()
        dlg.deleteLater()
        ew = self._widgets.get("ebooks")
        if ew is not None and hasattr(ew, "refresh_account_button"):
            ew.refresh_account_button()

    def _open_cnhifi_login(self) -> None:
        from ..cnhifi_login_dialog import CnhifiLoginDialog
        dlg = CnhifiLoginDialog(self, proxy=self._host.s.proxy_for("sites"))
        dlg.exec()
        dlg.deleteLater()
        mw = self._widgets.get("music")
        if mw is not None and hasattr(mw, "refresh_account_button"):
            mw.refresh_account_button()

    def _on_collection_netdisk_handoff(self, item, option, *, pick_files: bool = False) -> None:
        from ...core.automation_rules import PasswordVaultStore
        from ...core.netdisk_search_models import NetdiskHit
        from ...engines.netdisk import pwd_from_query

        ev_map: dict[str, str] = {}
        for ev in getattr(option, "evidence", ()) or ():
            if ":" in ev:
                k, v = ev.split(":", 1)
                ev_map[k] = v
        plat = ev_map.get("netdisk_platform", "") or "baidu"
        pwd = ev_map.get("netdisk_pwd", "") or pwd_from_query(getattr(option, "url", ""))
        unzip_pwd = ev_map.get("unzip_pwd", "").strip()
        if unzip_pwd:
            try:
                vault = PasswordVaultStore(_settings.app_dir())
                entries = vault.load()
                if not any(e.password == unzip_pwd for e in entries):
                    vault.remember(
                        unzip_pwd,
                        label="CNHiFi 默认解压密码",
                        platform=plat,
                    )
            except Exception:
                pass
        hit = NetdiskHit(
            platform=plat,
            title=getattr(item, "title", "") or getattr(option, "title", "") or "CNHiFi Hi-Res 原盘",
            url=getattr(option, "url", ""),
            password=pwd,
            source_name="CNHiFi Hi-Res",
        )
        if pick_files:
            self._on_netdisk_pick_files(hit)
            return
        receipt = self._admit_netdisk_hit_receipt(hit)
        self._last_admission_receipt = receipt
        if receipt.added:
            extra = f"（已记住解压密码 {unzip_pwd}）" if unzip_pwd else ""
            self._host.toast_requested.emit(f"已将 CNHiFi Hi-Res 网盘原盘加入队列{extra}")
            self.submitted.emit()
        elif receipt.blocked:
            self._host.toast_requested.emit(bt_policy.BT_REMOVED_MESSAGE)
        elif receipt.duplicates:
            self._host.toast_requested.emit("该网盘原盘已在下载队列中")
        elif receipt.errors:
            self._host.toast_requested.emit(f"未能加入下载：{receipt.errors[0]}")
        self._show_admission_results(receipt)

    def shutdown(self) -> None:
        self._cancel_cnhifi_lane()
        if not self._closed:
            self.cancel_all_searches(remember_interrupted=True)
        self._closed = True
        if hasattr(self, "loading_shimmer"):
            try:
                self.loading_shimmer.hide()
            except Exception:
                pass
        unbind = getattr(self, "_unbind_theme", None)
        if callable(unbind):
            try:
                unbind()
            except Exception:
                pass
        clk = getattr(self, "_count_clock", None)
        if clk is not None:
            try:
                clk.close()
            except Exception:
                pass
            self._count_clock = None
        for w in self._widgets.values():
            for meth in ("shutdown", "close_workspace"):
                fn = getattr(w, meth, None)
                if callable(fn):
                    try:
                        fn()
                    except Exception:
                        pass
            wait_fn = getattr(w, "wait_for_shutdown", None)
            if callable(wait_fn):
                try:
                    wait_fn(1500)
                except Exception:
                    pass
        for ctrl in self._controllers:
            for meth in ("shutdown", "close"):
                fn = getattr(ctrl, meth, None)
                if callable(fn):
                    try:
                        if meth == "shutdown":
                            fn(1500)
                        else:
                            fn()
                    except Exception:
                        pass
