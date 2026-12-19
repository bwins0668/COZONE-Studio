"""Minimalist Pure Music Downloader Workspace (MusicHubPage).

Replaces the legacy music player / HiFi acoustic console / dynamic recommendation hall
with a clean, focused, lightweight local music downloader:
- Strictly 2 search sources: ``聚合`` (multi-platform lossless) and ``CNHiFi`` (Hi-Res/DSD).
- Multi-tier selectable audio quality download (128k / 320k / FLAC / Hi-Res / Master-DSD).
- CNHiFi rolling anti-overflow download directly to the local music directory
  (single-track temp transfer -> local save -> immediate cloud temp cleanup / remote ZIP
  Range track-by-track extraction -> immediate staging cleanup).
- Zero playback engine, zero mini-player trigger, zero acoustic console.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
import subprocess
import sys
import threading
from typing import Any

from PySide6.QtCore import QEvent, QMargins, QObject, Qt, Signal
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from ...core import cnhifi_account, music_downloader as MD
from ...core.free_music_hub import FreeMusicHub, FreeMusicTrack
from ...core.hires_site_template import HiResAlbumDetail
from ...core.music_providers import CatalogItem
from ..cnhifi_login_dialog import CnhifiLoginDialog
from ..qthreads import FnWorker, disconnect_all, release
from . import theme
from .omnibar import is_cnhifi_url

_log = logging.getLogger("cozone.studio.page_music")

# Expose strictly the 2 user-facing sources for UI & contract verification.
VISIBLE_MUSIC_SOURCES: tuple[tuple[str, str], ...] = MD.MUSIC_DOWNLOAD_SOURCES


def _format_duration(seconds: int) -> str:
    sec = max(0, int(seconds or 0))
    if sec <= 0:
        return "--:--"
    m, s = divmod(sec, 60)
    if m >= 60:
        h, m = divmod(m, 60)
        return f"{h:d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def _open_local_path(target: Path) -> None:
    """Open a downloaded file's folder (or the folder itself) in the OS file manager."""
    try:
        p = Path(target)
        if not p.exists():
            p = p.parent
        if sys.platform == "win32":
            if p.is_file():
                subprocess.Popen(["explorer", "/select,", str(p)], close_fds=True)
            else:
                os.startfile(str(p))  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            cmd = ["open", "-R", str(p)] if p.is_file() else ["open", str(p)]
            subprocess.Popen(cmd, close_fds=True)
        else:
            folder = p.parent if p.is_file() else p
            subprocess.Popen(["xdg-open", str(folder)], close_fds=True)
    except Exception as exc:  # noqa: BLE001
        _log.debug("Failed to open local path %s: %s", target, exc)


class _DownloadSignalBridge(QObject):
    """Thread-safe signal bridge from background download worker to GUI thread."""

    progress = Signal(str, int, int, str)  # job_id, current, total, status_text


class _AggregateTrackRow(QFrame):
    """Compact flat result row for an aggregated track with per-row quality & download button."""

    download_requested = Signal(int, str)  # row_index, quality_key
    open_saved_requested = Signal(str)  # local file path
    checked_changed = Signal()

    def __init__(self, row_index: int, track: FreeMusicTrack, default_quality: str, parent=None):
        super().__init__(parent)
        self.setObjectName("musicDlTrackRow")
        self.row_index = row_index
        self.track = track
        self._saved_path: Path | None = None
        self._downloading = False

        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 8, 12, 8)
        lay.setSpacing(10)

        self.chk = QCheckBox(self)
        self.chk.setAccessibleName(f"选择 {track.title}")
        self.chk.toggled.connect(lambda _c: self.checked_changed.emit())
        lay.addWidget(self.chk, 0, Qt.AlignVCenter)

        self.idx_lbl = QLabel(f"{row_index + 1:02d}", self)
        self.idx_lbl.setProperty("role", "muted")
        self.idx_lbl.setFixedWidth(26)
        self.idx_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        lay.addWidget(self.idx_lbl, 0, Qt.AlignVCenter)

        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(2)

        self.title_lbl = QLabel(track.title or "未命名曲目", self)
        self.title_lbl.setObjectName("musicDlRowTitle")
        self.title_lbl.setTextFormat(Qt.PlainText)
        self.title_lbl.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        text_col.addWidget(self.title_lbl)

        sub_row = QHBoxLayout()
        sub_row.setContentsMargins(0, 0, 0, 0)
        sub_row.setSpacing(8)
        parts = [p for p in (track.artist, track.album, track.source_label) if str(p or "").strip()]
        self.sub_lbl = QLabel(" · ".join(parts) if parts else track.source_label, self)
        self.sub_lbl.setProperty("role", "muted")
        self.sub_lbl.setTextFormat(Qt.PlainText)
        sub_row.addWidget(self.sub_lbl, 0)

        self.status_lbl = QLabel("", self)
        self.status_lbl.setObjectName("musicDlRowStatus")
        self.status_lbl.setTextFormat(Qt.PlainText)
        self.status_lbl.hide()
        sub_row.addWidget(self.status_lbl, 0)
        sub_row.addStretch(1)
        text_col.addLayout(sub_row)
        lay.addLayout(text_col, 1)

        self.dur_lbl = QLabel(_format_duration(track.duration_s), self)
        self.dur_lbl.setObjectName("musicDlRowDuration")
        self.dur_lbl.setProperty("role", "muted")
        self.dur_lbl.setFixedWidth(52)
        self.dur_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        lay.addWidget(self.dur_lbl, 0, Qt.AlignVCenter)

        self.row_quality = QComboBox(self)
        self.row_quality.setObjectName("musicDlRowQuality")
        self.row_quality.setAccessibleName("单曲下载音质")
        self.row_quality.setFixedWidth(134)
        for q_key, q_label, _q_short in MD.MUSIC_QUALITY_TIERS:
            self.row_quality.addItem(q_label, q_key)
        self.set_quality(default_quality)
        lay.addWidget(self.row_quality, 0, Qt.AlignVCenter)

        self.dl_btn = QPushButton("下载", self)
        self.dl_btn.setObjectName("musicDlRowBtn")
        self.dl_btn.setProperty("tier", "primary")
        self.dl_btn.setFixedWidth(84)
        self.dl_btn.setMinimumHeight(30)
        self.dl_btn.setCursor(Qt.PointingHandCursor)
        self.dl_btn.clicked.connect(self._on_btn_clicked)
        lay.addWidget(self.dl_btn, 0, Qt.AlignVCenter)

    def set_quality(self, quality_key: str) -> None:
        norm = MD.normalize_quality(quality_key)
        idx = self.row_quality.findData(norm)
        if idx >= 0:
            self.row_quality.setCurrentIndex(idx)

    def selected_quality(self) -> str:
        return MD.normalize_quality(str(self.row_quality.currentData() or MD.DEFAULT_DOWNLOAD_QUALITY))

    def _on_btn_clicked(self) -> None:
        if self._saved_path is not None and self._saved_path.exists():
            self.open_saved_requested.emit(str(self._saved_path))
            return
        if self._downloading:
            return
        self.download_requested.emit(self.row_index, self.selected_quality())

    def set_downloading(self, status_text: str) -> None:
        self._downloading = True
        self.dl_btn.setEnabled(False)
        self.dl_btn.setText("下载中")
        self.status_lbl.setText(status_text[:34])
        self.status_lbl.show()

    def set_completed(self, saved_path: Path, badge: str = "") -> None:
        self._downloading = False
        self._saved_path = saved_path
        self.dl_btn.setEnabled(True)
        self.dl_btn.setProperty("tier", "secondary")
        self.dl_btn.style().unpolish(self.dl_btn)
        self.dl_btn.style().polish(self.dl_btn)
        self.dl_btn.setText("打开文件")
        self.status_lbl.setText(f"已保存{(' · ' + badge) if badge else ''}")
        self.status_lbl.show()

    def set_failed(self, err_text: str) -> None:
        self._downloading = False
        self.dl_btn.setEnabled(True)
        self.dl_btn.setText("重试")
        self.status_lbl.setText((err_text or "下载失败")[:36])
        self.status_lbl.show()


class _CnhifiAlbumRow(QFrame):
    """Compact flat result row for a CNHiFi Hi-Res album with rolling local download."""

    inspect_requested = Signal(int)
    rolling_download_requested = Signal(int)

    def __init__(self, row_index: int, album: CatalogItem, spec_badge: str, parent=None):
        super().__init__(parent)
        self.setObjectName("musicDlAlbumRow")
        self.row_index = row_index
        self.album = album
        self.spec_badge = spec_badge

        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 9, 12, 9)
        lay.setSpacing(10)

        idx_lbl = QLabel(f"{row_index + 1:02d}", self)
        idx_lbl.setProperty("role", "muted")
        idx_lbl.setFixedWidth(26)
        idx_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        lay.addWidget(idx_lbl, 0, Qt.AlignVCenter)

        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(2)

        self.title_lbl = QLabel(album.title or "CNHiFi 专辑", self)
        self.title_lbl.setObjectName("musicDlRowTitle")
        self.title_lbl.setTextFormat(Qt.PlainText)
        text_col.addWidget(self.title_lbl)

        artist = ", ".join(album.creators) if album.creators else ""
        sub_parts = [p for p in (artist, album.year, "CNHiFi 母带库") if str(p or "").strip()]
        self.sub_lbl = QLabel(" · ".join(sub_parts), self)
        self.sub_lbl.setProperty("role", "muted")
        self.sub_lbl.setTextFormat(Qt.PlainText)
        text_col.addWidget(self.sub_lbl)
        lay.addLayout(text_col, 1)

        if spec_badge:
            self.spec_lbl = QLabel(spec_badge, self)
            self.spec_lbl.setObjectName("musicDlSpecBadge")
            self.spec_lbl.setTextFormat(Qt.PlainText)
            self.spec_lbl.setAlignment(Qt.AlignCenter)
            lay.addWidget(self.spec_lbl, 0, Qt.AlignVCenter)

        self.inspect_btn = QPushButton("选曲 / 镜像", self)
        self.inspect_btn.setObjectName("musicDlInspectBtn")
        self.inspect_btn.setMinimumHeight(30)
        self.inspect_btn.setCursor(Qt.PointingHandCursor)
        self.inspect_btn.clicked.connect(lambda: self.inspect_requested.emit(self.row_index))
        lay.addWidget(self.inspect_btn, 0, Qt.AlignVCenter)

        self.rolling_btn = QPushButton("滚动防爆下载", self)
        self.rolling_btn.setObjectName("musicDlRollingBtn")
        self.rolling_btn.setProperty("tier", "primary")
        self.rolling_btn.setMinimumHeight(30)
        self.rolling_btn.setMinimumWidth(112)
        self.rolling_btn.setCursor(Qt.PointingHandCursor)
        self.rolling_btn.clicked.connect(lambda: self.rolling_download_requested.emit(self.row_index))
        lay.addWidget(self.rolling_btn, 0, Qt.AlignVCenter)


class MusicHubPage(QWidget):
    """Pure Music Downloader page — search box + 2 sources (聚合 / CNHiFi) + multi-tier & rolling local download."""

    section_changed = Signal(str)
    open_accounts_requested = Signal()
    submitted = Signal()

    def __init__(self, host: Any = None, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("musicDownloaderPage")
        self.host = host
        self._settings = getattr(host, "settings", None)
        self._hub = FreeMusicHub()

        self._source: str = "aggregate"
        self._quality: str = MD.DEFAULT_DOWNLOAD_QUALITY
        self._dest_dir: Path = MD.default_music_download_dir(self._settings)

        self._tracks: list[FreeMusicTrack] = []
        self._track_rows: list[_AggregateTrackRow] = []
        self._albums: list[CatalogItem] = []
        self._album_badges: list[str] = []
        self._active_album_detail: HiResAlbumDetail | None = None
        self._active_detail_album: CatalogItem | None = None

        self._search_worker: FnWorker | None = None
        self._detail_worker: FnWorker | None = None
        self._dl_worker: FnWorker | None = None
        self._dl_stop_event: threading.Event | None = None
        self._active_job_id: str = ""
        self._last_saved_dir: Path | None = None

        self._dl_bridge = _DownloadSignalBridge(self)
        self._dl_bridge.progress.connect(self._on_download_progress_ui)

        self._build_ui()
        self._refresh_source_ui()
        self._refresh_cnhifi_account_badge()
        self.apply_theme()

    # ------------------------------------------------------------------
    # Compatibility surface expected by StudioWindow / audits
    # ------------------------------------------------------------------
    def is_playing(self) -> bool:
        return False

    def pause_if_playing(self) -> None:
        """No-op: music playback is intentionally removed (pure downloader)."""
        return None

    def current_track_summary(self) -> None:
        return None

    def current_source(self) -> str:
        return self._source

    def current_quality(self) -> str:
        return self._quality

    def set_section(self, section: str) -> None:
        sec = str(section or "").strip().lower()
        if sec in ("music_cnhifi", "music_sources", "cnhifi"):
            self.set_source("cnhifi")
        else:
            self._refresh_source_ui()

    def set_source(self, source: str) -> None:
        norm = MD.normalize_source(source)
        if norm == self._source:
            self._refresh_source_ui()
            return
        self._source = norm
        self._hide_detail_panel()
        self._refresh_source_ui()
        # Re-run search smoothly if there is already a keyword in the search box.
        kw = self.search_input.text().strip()
        if kw:
            self._start_search(kw)
        else:
            self._clear_results_list()
            self._show_empty_state()

    def set_quality(self, quality: str) -> None:
        norm = MD.normalize_quality(quality)
        self._quality = norm
        idx = self.quality_combo.findData(norm)
        if idx >= 0 and self.quality_combo.currentIndex() != idx:
            self.quality_combo.setCurrentIndex(idx)
        for row in self._track_rows:
            row.set_quality(norm)

    def search_keyword(self, keyword: str) -> None:
        text = str(keyword or "").strip()
        if not text:
            return
        if is_cnhifi_url(text) and self._source != "cnhifi":
            self._source = "cnhifi"
            self._refresh_source_ui()
        self.search_input.setText(text)
        self._start_search(text)

    def shutdown(self) -> None:
        if self._dl_stop_event is not None:
            self._dl_stop_event.set()
        for attr in ("_search_worker", "_detail_worker", "_dl_worker"):
            w = getattr(self, attr, None)
            if w is not None:
                disconnect_all(w.done)
                w.cancel()
                release(w)
                setattr(self, attr, None)

    def closeEvent(self, event) -> None:  # noqa: N802
        self.shutdown()
        super().closeEvent(event)

    # ------------------------------------------------------------------
    # UI Construction (Clean Search Box + 2 Sources + Flat Results List)
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(20, 18, 20, 16)
        root.setSpacing(12)

        # ---- Top Search Card (Strictly Search Box + 2 Sources + Multi-tier Quality)
        self.search_card = QFrame(self)
        self.search_card.setObjectName("musicDlSearchCard")
        sc_lay = QVBoxLayout(self.search_card)
        sc_lay.setContentsMargins(16, 14, 16, 12)
        sc_lay.setSpacing(10)

        bar = QHBoxLayout()
        bar.setSpacing(10)

        # 2-source segmented pill: 聚合 | CNHiFi
        self.source_group = QFrame(self.search_card)
        self.source_group.setObjectName("musicDlSourceGroup")
        sg_lay = QHBoxLayout(self.source_group)
        sg_lay.setContentsMargins(3, 3, 3, 3)
        sg_lay.setSpacing(2)

        self.source_aggregate_btn = QPushButton("聚合", self.source_group)
        self.source_aggregate_btn.setObjectName("musicDlSourceAgg")
        self.source_aggregate_btn.setCheckable(True)
        self.source_aggregate_btn.setMinimumHeight(32)
        self.source_aggregate_btn.setMinimumWidth(68)
        self.source_aggregate_btn.setCursor(Qt.PointingHandCursor)
        self.source_aggregate_btn.clicked.connect(lambda: self.set_source("aggregate"))
        sg_lay.addWidget(self.source_aggregate_btn)

        self.source_cnhifi_btn = QPushButton("CNHiFi", self.source_group)
        self.source_cnhifi_btn.setObjectName("musicDlSourceCnhifi")
        self.source_cnhifi_btn.setCheckable(True)
        self.source_cnhifi_btn.setMinimumHeight(32)
        self.source_cnhifi_btn.setMinimumWidth(78)
        self.source_cnhifi_btn.setCursor(Qt.PointingHandCursor)
        self.source_cnhifi_btn.clicked.connect(lambda: self.set_source("cnhifi"))
        sg_lay.addWidget(self.source_cnhifi_btn)
        bar.addWidget(self.source_group, 0, Qt.AlignVCenter)

        # Main Search Input
        self.search_input = QLineEdit(self.search_card)
        self.search_input.setObjectName("musicDlSearchInput")
        self.search_input.setAccessibleName("音乐下载搜索框")
        self.search_input.setPlaceholderText("")
        self.search_input.setClearButtonEnabled(True)
        self.search_input.setMinimumHeight(38)
        self.search_input.returnPressed.connect(self._on_search_clicked)
        bar.addWidget(self.search_input, 1)

        # Multi-tier Quality Selector (active in 聚合 mode)
        self.quality_combo = QComboBox(self.search_card)
        self.quality_combo.setObjectName("musicDlQualityCombo")
        self.quality_combo.setAccessibleName("默认下载音质")
        self.quality_combo.setMinimumHeight(38)
        self.quality_combo.setMinimumWidth(142)
        for q_key, q_label, _q_short in MD.MUSIC_QUALITY_TIERS:
            self.quality_combo.addItem(q_label, q_key)
        default_idx = self.quality_combo.findData(self._quality)
        if default_idx >= 0:
            self.quality_combo.setCurrentIndex(default_idx)
        self.quality_combo.currentIndexChanged.connect(self._on_global_quality_changed)
        bar.addWidget(self.quality_combo, 0, Qt.AlignVCenter)

        # Search Primary Button
        self.search_btn = QPushButton("搜索", self.search_card)
        self.search_btn.setObjectName("musicDlSearchBtn")
        self.search_btn.setProperty("tier", "primary")
        self.search_btn.setMinimumHeight(38)
        self.search_btn.setMinimumWidth(84)
        self.search_btn.setCursor(Qt.PointingHandCursor)
        self.search_btn.clicked.connect(self._on_search_clicked)
        bar.addWidget(self.search_btn, 0, Qt.AlignVCenter)
        sc_lay.addLayout(bar)

        # Utility row: status on left, save directory + batch / CNHiFi account actions on right
        util_row = QHBoxLayout()
        util_row.setSpacing(8)

        self.status_lbl = QLabel("选择搜索源并输入关键词开始下载", self.search_card)
        self.status_lbl.setObjectName("musicDlStatusLabel")
        self.status_lbl.setProperty("role", "muted")
        self.status_lbl.setTextFormat(Qt.PlainText)
        self.status_lbl.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        util_row.addWidget(self.status_lbl, 1)

        # Batch controls (aggregate mode)
        self.select_all_chk = QCheckBox("全选", self.search_card)
        self.select_all_chk.setObjectName("musicDlSelectAll")
        self.select_all_chk.toggled.connect(self._on_select_all_toggled)
        self.select_all_chk.hide()
        util_row.addWidget(self.select_all_chk, 0, Qt.AlignVCenter)

        self.batch_dl_btn = QPushButton("批量下载", self.search_card)
        self.batch_dl_btn.setObjectName("musicDlBatchBtn")
        self.batch_dl_btn.setProperty("tier", "primary")
        self.batch_dl_btn.setMinimumHeight(28)
        self.batch_dl_btn.setCursor(Qt.PointingHandCursor)
        self.batch_dl_btn.clicked.connect(self._on_batch_download_clicked)
        self.batch_dl_btn.hide()
        util_row.addWidget(self.batch_dl_btn, 0, Qt.AlignVCenter)

        # CNHiFi account & Netdisk account buttons (CNHiFi mode)
        self.cnhifi_account_btn = QPushButton("CNHiFi 账号", self.search_card)
        self.cnhifi_account_btn.setObjectName("musicDlCnhifiAccountBtn")
        self.cnhifi_account_btn.setMinimumHeight(28)
        self.cnhifi_account_btn.setCursor(Qt.PointingHandCursor)
        self.cnhifi_account_btn.clicked.connect(self._open_cnhifi_login)
        self.cnhifi_account_btn.hide()
        util_row.addWidget(self.cnhifi_account_btn, 0, Qt.AlignVCenter)

        self.netdisk_account_btn = QPushButton("网盘账号", self.search_card)
        self.netdisk_account_btn.setObjectName("musicDlNetdiskAccountBtn")
        self.netdisk_account_btn.setMinimumHeight(28)
        self.netdisk_account_btn.setCursor(Qt.PointingHandCursor)
        self.netdisk_account_btn.clicked.connect(lambda: self.open_accounts_requested.emit())
        self.netdisk_account_btn.hide()
        util_row.addWidget(self.netdisk_account_btn, 0, Qt.AlignVCenter)

        # Save directory buttons (always accessible)
        self.change_dir_btn = QPushButton("保存位置", self.search_card)
        self.change_dir_btn.setObjectName("musicDlChangeDirBtn")
        self.change_dir_btn.setMinimumHeight(28)
        self.change_dir_btn.setCursor(Qt.PointingHandCursor)
        self.change_dir_btn.setToolTip("选择保存目录")
        self.change_dir_btn.clicked.connect(self._choose_dest_dir)
        util_row.addWidget(self.change_dir_btn, 0, Qt.AlignVCenter)

        self.open_dir_btn = QPushButton("打开目录", self.search_card)
        self.open_dir_btn.setObjectName("musicDlOpenDirBtn")
        self.open_dir_btn.setMinimumHeight(28)
        self.open_dir_btn.setCursor(Qt.PointingHandCursor)
        self.open_dir_btn.clicked.connect(self._open_dest_dir)
        util_row.addWidget(self.open_dir_btn, 0, Qt.AlignVCenter)

        sc_lay.addLayout(util_row)
        root.addWidget(self.search_card, 0)

        # ---- Main Area: Flat Results List + Optional CNHiFi Detail Drawer
        self.body_splitter = QSplitter(Qt.Vertical, self)
        self.body_splitter.setChildrenCollapsible(False)

        self.results_container = QWidget(self.body_splitter)
        rc_lay = QVBoxLayout(self.results_container)
        rc_lay.setContentsMargins(0, 0, 0, 0)
        rc_lay.setSpacing(0)

        # Calm minimal empty state (no marketing wall)
        self.empty_box = QFrame(self.results_container)
        self.empty_box.setObjectName("musicDlEmptyBox")
        eb_lay = QVBoxLayout(self.empty_box)
        eb_lay.setContentsMargins(24, 48, 24, 48)
        eb_lay.setSpacing(6)
        eb_lay.setAlignment(Qt.AlignCenter)

        self.empty_title = QLabel("音乐下载器", self.empty_box)
        self.empty_title.setObjectName("musicDlEmptyTitle")
        self.empty_title.setAlignment(Qt.AlignCenter)
        eb_lay.addWidget(self.empty_title)

        self.empty_desc = QLabel(
            "聚合支持 128k / 320k / FLAC / Hi-Res / 母带 多档音质直下本地\n"
            "CNHiFi 支持 Hi-Res / DSD 专辑滚动防爆下载，逐首转存并自动清理云盘临时文件",
            self.empty_box,
        )
        self.empty_desc.setProperty("role", "muted")
        self.empty_desc.setAlignment(Qt.AlignCenter)
        self.empty_desc.setWordWrap(True)
        self.empty_desc.setMinimumWidth(560)
        eb_lay.addWidget(self.empty_desc)
        rc_lay.addWidget(self.empty_box, 1)

        self.results_list = QListWidget(self.results_container)
        self.results_list.setObjectName("musicDlResultsList")
        self.results_list.setSelectionMode(QListWidget.NoSelection)
        self.results_list.setFocusPolicy(Qt.NoFocus)
        self.results_list.setSpacing(0)
        self.results_list.setContentsMargins(0, 0, 0, 0)
        self.results_list.hide()
        rc_lay.addWidget(self.results_list, 1)

        # ---- Expandable CNHiFi Album Detail & Rolling Track Picker Panel
        self.detail_panel = QFrame(self.body_splitter)
        self.detail_panel.setObjectName("musicDlDetailPanel")
        dp_lay = QVBoxLayout(self.detail_panel)
        dp_lay.setContentsMargins(14, 12, 14, 12)
        dp_lay.setSpacing(8)

        dp_hdr = QHBoxLayout()
        dp_hdr.setSpacing(8)
        self.detail_title_lbl = QLabel("", self.detail_panel)
        self.detail_title_lbl.setObjectName("musicDlDetailTitle")
        self.detail_title_lbl.setTextFormat(Qt.PlainText)
        dp_hdr.addWidget(self.detail_title_lbl, 1)

        self.detail_spec_lbl = QLabel("", self.detail_panel)
        self.detail_spec_lbl.setObjectName("musicDlSpecBadge")
        self.detail_spec_lbl.setTextFormat(Qt.PlainText)
        dp_hdr.addWidget(self.detail_spec_lbl, 0)

        self.detail_close_btn = QPushButton("收起", self.detail_panel)
        self.detail_close_btn.setMinimumHeight(26)
        self.detail_close_btn.setCursor(Qt.PointingHandCursor)
        self.detail_close_btn.clicked.connect(self._hide_detail_panel)
        dp_hdr.addWidget(self.detail_close_btn, 0)
        dp_lay.addLayout(dp_hdr)

        dp_mirror_row = QHBoxLayout()
        dp_mirror_row.setSpacing(8)
        dp_mirror_row.addWidget(QLabel("网盘镜像：", self.detail_panel), 0)
        self.mirror_combo = QComboBox(self.detail_panel)
        self.mirror_combo.setObjectName("musicDlMirrorCombo")
        self.mirror_combo.setMinimumWidth(220)
        dp_mirror_row.addWidget(self.mirror_combo, 1)

        self.copy_mirror_btn = QPushButton("复制链接与提取码", self.detail_panel)
        self.copy_mirror_btn.setMinimumHeight(28)
        self.copy_mirror_btn.setCursor(Qt.PointingHandCursor)
        self.copy_mirror_btn.clicked.connect(self._copy_selected_mirror)
        dp_mirror_row.addWidget(self.copy_mirror_btn, 0)

        self.detail_rolling_dl_btn = QPushButton("滚动防爆下载选中到本地", self.detail_panel)
        self.detail_rolling_dl_btn.setObjectName("musicDlDetailRollingBtn")
        self.detail_rolling_dl_btn.setProperty("tier", "primary")
        self.detail_rolling_dl_btn.setMinimumHeight(28)
        self.detail_rolling_dl_btn.setCursor(Qt.PointingHandCursor)
        self.detail_rolling_dl_btn.clicked.connect(self._start_detail_rolling_download)
        dp_mirror_row.addWidget(self.detail_rolling_dl_btn, 0)
        dp_lay.addLayout(dp_mirror_row)

        self.detail_hint_lbl = QLabel("", self.detail_panel)
        self.detail_hint_lbl.setProperty("role", "muted")
        self.detail_hint_lbl.setWordWrap(True)
        self.detail_hint_lbl.setTextFormat(Qt.PlainText)
        dp_lay.addWidget(self.detail_hint_lbl)

        self.detail_tracks_list = QListWidget(self.detail_panel)
        self.detail_tracks_list.setObjectName("musicDlDetailTracks")
        self.detail_tracks_list.setMaximumHeight(168)
        dp_lay.addWidget(self.detail_tracks_list)

        self.detail_panel.hide()
        root.addWidget(self.body_splitter, 1)

        # ---- Bottom Active Download Strip (hidden when idle; zero player!)
        self.progress_bar_card = QFrame(self)
        self.progress_bar_card.setObjectName("musicDlProgressCard")
        pb_lay = QHBoxLayout(self.progress_bar_card)
        pb_lay.setContentsMargins(14, 10, 14, 10)
        pb_lay.setSpacing(10)

        self.dl_status_lbl = QLabel("", self.progress_bar_card)
        self.dl_status_lbl.setObjectName("musicDlActiveStatus")
        self.dl_status_lbl.setTextFormat(Qt.PlainText)
        self.dl_status_lbl.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        pb_lay.addWidget(self.dl_status_lbl, 1)

        self.dl_progress = QProgressBar(self.progress_bar_card)
        self.dl_progress.setObjectName("musicDlProgressBar")
        self.dl_progress.setFixedWidth(180)
        self.dl_progress.setFixedHeight(8)
        self.dl_progress.setTextVisible(False)
        self.dl_progress.setRange(0, 100)
        pb_lay.addWidget(self.dl_progress, 0, Qt.AlignVCenter)

        self.dl_action_btn = QPushButton("取消", self.progress_bar_card)
        self.dl_action_btn.setObjectName("musicDlCancelBtn")
        self.dl_action_btn.setMinimumHeight(28)
        self.dl_action_btn.setCursor(Qt.PointingHandCursor)
        self.dl_action_btn.clicked.connect(self._on_progress_action_clicked)
        pb_lay.addWidget(self.dl_action_btn, 0, Qt.AlignVCenter)

        self.dl_open_btn = QPushButton("打开位置", self.progress_bar_card)
        self.dl_open_btn.setObjectName("musicDlDoneOpenBtn")
        self.dl_open_btn.setMinimumHeight(28)
        self.dl_open_btn.setCursor(Qt.PointingHandCursor)
        self.dl_open_btn.clicked.connect(self._open_last_saved_dir)
        self.dl_open_btn.hide()
        pb_lay.addWidget(self.dl_open_btn, 0, Qt.AlignVCenter)

        self.progress_bar_card.hide()
        root.addWidget(self.progress_bar_card, 0)

    # ------------------------------------------------------------------
    # Theming (Native Dark & Soft Sand Light tokens — zero pure white/black)
    # ------------------------------------------------------------------
    def apply_theme(self, theme_name: str = "") -> None:
        th_name = theme_name or getattr(theme.studio_theme, "name", "obsidian")
        acc_key = getattr(theme.studio_theme, "accent", "cobalt")
        t = theme.resolved_tokens(th_name, acc_key)
        bg = t["bg"]
        card = t["card"]
        card2 = t["card2"]
        inp = t["input"]
        border = t["border"]
        border_h = t.get("border_strong", border)
        text = t["text"]
        muted = t["muted"]
        accent = t["accent"]
        accent_fg = t["accent_fg"]
        accent_soft = t.get("accent_bg", card2)
        track_bg = t.get("track", card2)

        self.setStyleSheet(
            f"""
            QWidget#musicDownloaderPage {{
                background: {bg};
                color: {text};
            }}
            QFrame#musicDlSearchCard, QFrame#musicDlDetailPanel, QFrame#musicDlProgressCard {{
                background: {card};
                border: 1px solid {border};
                border-radius: 12px;
            }}
            QFrame#musicDlSourceGroup {{
                background: {card2};
                border: 1px solid {border};
                border-radius: 9px;
            }}
            QPushButton#musicDlSourceAgg, QPushButton#musicDlSourceCnhifi {{
                background: transparent;
                color: {muted};
                border: none;
                border-radius: 6px;
                padding: 4px 12px;
                font-weight: 600;
            }}
            QPushButton#musicDlSourceAgg:checked, QPushButton#musicDlSourceCnhifi:checked {{
                background: {accent};
                color: {accent_fg};
            }}
            QLineEdit#musicDlSearchInput {{
                background: {inp};
                color: {text};
                border: 1px solid {border};
                border-radius: 9px;
                padding: 6px 12px;
                font-size: 13px;
            }}
            QLineEdit#musicDlSearchInput:focus {{
                border: 1px solid {accent};
            }}
            QComboBox#musicDlQualityCombo, QComboBox#musicDlRowQuality, QComboBox#musicDlMirrorCombo {{
                background: {inp};
                color: {text};
                border: 1px solid {border};
                border-radius: 8px;
                padding: 4px 10px;
            }}
            QListWidget#musicDlResultsList, QListWidget#musicDlDetailTracks {{
                background: transparent;
                border: none;
                outline: none;
                padding: 0px;
            }}
            QListWidget#musicDlResultsList::item {{
                background: transparent;
                border: none;
                padding: 0px 0px 6px 0px;
                margin: 0px;
            }}
            QFrame#musicDlTrackRow, QFrame#musicDlAlbumRow {{
                background: {card};
                border: 1px solid {border};
                border-radius: 10px;
            }}
            QFrame#musicDlTrackRow:hover, QFrame#musicDlAlbumRow:hover {{
                border-color: {border_h};
            }}
            QLabel#musicDlRowTitle, QLabel#musicDlDetailTitle {{
                color: {text};
                font-weight: 600;
                font-size: 13px;
            }}
            QLabel#musicDlRowStatus {{
                background: {accent_soft};
                color: {accent};
                border-radius: 4px;
                padding: 1px 6px;
                font-size: 11px;
                font-weight: 600;
            }}
            QLabel#musicDlEmptyTitle {{
                color: {text};
                font-size: 18px;
                font-weight: 600;
            }}
            QLabel#musicDlSpecBadge {{
                background: {accent_soft};
                color: {accent};
                border: 1px solid {border};
                border-radius: 6px;
                padding: 2px 8px;
                font-size: 11px;
                font-weight: 600;
            }}
            QLabel#musicDlRowDuration {{
                font-family: "Cascadia Mono", "Consolas", monospace;
                font-size: 12px;
            }}
            QCheckBox#musicDlSelectAll::indicator:indeterminate {{
                background: {accent};
                border: 1px solid {accent};
                border-radius: 3px;
            }}
            QFrame#musicDlEmptyBox {{
                background: transparent;
                border: none;
            }}
            QProgressBar#musicDlProgressBar {{
                background: {track_bg};
                border: 1px solid {border_h};
                border-radius: 4px;
            }}
            QProgressBar#musicDlProgressBar::chunk {{
                background: {accent};
                border-radius: 3px;
            }}
            """
        )

    # ------------------------------------------------------------------
    # Source / Directory / Account Helpers
    # ------------------------------------------------------------------
    def _refresh_source_ui(self) -> None:
        is_agg = self._source == "aggregate"
        self.source_aggregate_btn.setChecked(is_agg)
        self.source_cnhifi_btn.setChecked(not is_agg)
        self.quality_combo.setVisible(is_agg)
        self.cnhifi_account_btn.setVisible(not is_agg)
        self.netdisk_account_btn.setVisible(not is_agg)
        if not is_agg:
            self._refresh_cnhifi_account_badge()
        if not self._tracks and not self._albums:
            self.status_lbl.setText(
                "选择搜索源并输入关键词开始下载"
                if is_agg
                else "CNHiFi 搜索专辑或粘贴详情链接，滚动防爆直下本地"
            )
        self._update_batch_controls()
        self.change_dir_btn.setToolTip("选择保存目录")

    def _refresh_cnhifi_account_badge(self) -> None:
        try:
            acct = cnhifi_account.active_account()
            if acct is not None and acct.logged_in:
                rem = getattr(acct, "cooldown_remaining", 0.0)
                if rem > 0:
                    mins = max(1, int((rem + 59) // 60))
                    self.cnhifi_account_btn.setText(f"CNHiFi 冷却({mins}m)")
                else:
                    self.cnhifi_account_btn.setText("CNHiFi 已登录")
                return
        except Exception:  # noqa: BLE001
            pass
        self.cnhifi_account_btn.setText("CNHiFi 账号")

    def _open_cnhifi_login(self) -> None:
        dlg = CnhifiLoginDialog(self)
        dlg.changed.connect(self._refresh_cnhifi_account_badge)
        dlg.exec()
        self._refresh_cnhifi_account_badge()

    def _choose_dest_dir(self) -> None:
        chosen = QFileDialog.getExistingDirectory(
            self,
            "选择音乐本地保存目录",
            str(self._dest_dir),
        )
        if chosen:
            self._dest_dir = Path(chosen)
            self.change_dir_btn.setToolTip("选择保存目录")
            self.status_lbl.setText(f"已将下载目录设为：{self._dest_dir}")

    def _open_dest_dir(self) -> None:
        self._dest_dir.mkdir(parents=True, exist_ok=True)
        _open_local_path(self._dest_dir)

    def _open_last_saved_dir(self) -> None:
        target = self._last_saved_dir if (self._last_saved_dir and self._last_saved_dir.exists()) else self._dest_dir
        target.mkdir(parents=True, exist_ok=True)
        _open_local_path(target)

    def _on_global_quality_changed(self) -> None:
        q = MD.normalize_quality(str(self.quality_combo.currentData() or MD.DEFAULT_DOWNLOAD_QUALITY))
        self._quality = q
        for row in self._track_rows:
            row.set_quality(q)

    # ------------------------------------------------------------------
    # Search Flow (Strictly 聚合 or CNHiFi)
    # ------------------------------------------------------------------
    def _on_search_clicked(self) -> None:
        kw = self.search_input.text().strip()
        if not kw:
            self.status_lbl.setText("请先输入歌名、歌手或专辑关键词")
            self.search_input.setFocus()
            return
        if is_cnhifi_url(kw) and self._source != "cnhifi":
            self._source = "cnhifi"
            self._refresh_source_ui()
        if not is_cnhifi_url(kw) and not kw.lower().startswith(("http://", "https://")):
            try:
                from cozone.core.search_history_store import shared_search_history_store
                shared_search_history_store().record("cnhifi" if self._source == "cnhifi" else "music", kw)
            except Exception:
                pass
        self._start_search(kw)

    def _start_search(self, keyword: str) -> None:
        if self._search_worker is not None:
            disconnect_all(self._search_worker.done)
            self._search_worker.cancel()
            release(self._search_worker)
            self._search_worker = None

        src = self._source
        self._hide_detail_panel()
        self.search_btn.setEnabled(False)
        self.search_btn.setText("搜索中…")
        self.status_lbl.setText(f"正在「{'聚合' if src == 'aggregate' else 'CNHiFi'}」中搜索：{keyword}…")

        def _work(stop_fn):
            return MD.search_music(src, keyword, limit=30, hub=self._hub, stop=stop_fn)

        w = FnWorker(_work, abandon=True)
        w.done.connect(lambda res, err, _s=src: self._on_search_done(res, err, _s), Qt.QueuedConnection)
        self._search_worker = w
        w.start()

    def _on_search_done(self, res: Any, err: Any, expected_source: str) -> None:
        if self._search_worker is not None:
            release(self._search_worker)
            self._search_worker = None
        self.search_btn.setEnabled(True)
        self.search_btn.setText("搜索")
        if expected_source != self._source:
            return
        if err:
            self.status_lbl.setText(f"搜索失败：{err}")
            return
        if not isinstance(res, MD.MusicSearchResult):
            self.status_lbl.setText("未获取到搜索结果")
            return

        self._clear_results_list()
        if res.source == "aggregate":
            self._tracks = list(res.tracks)
            if not self._tracks:
                self._show_empty_state()
                self.status_lbl.setText(res.warnings[0] if res.warnings else "未找到匹配歌曲")
                return
            self._populate_aggregate_rows()
            self.status_lbl.setText(
                f"聚合找到 {len(self._tracks)} 首歌曲 · 当前默认音质：{MD.quality_label(self._quality)}"
            )
            return

        # CNHiFi results
        self._albums = list(res.albums)
        self._album_badges = list(res.spec_badges)
        if not self._albums:
            self._show_empty_state()
            self.status_lbl.setText(res.warnings[0] if res.warnings else "CNHiFi 暂无匹配专辑")
            return
        self._populate_cnhifi_rows()
        warn_tail = f"（{res.warnings[0]}）" if res.warnings else ""
        self.status_lbl.setText(f"CNHiFi 找到 {len(self._albums)} 张母带专辑 · 支持滚动防爆下载到本地{warn_tail}")

    def _clear_results_list(self) -> None:
        self.results_list.clear()
        self._tracks.clear()
        self._track_rows.clear()
        self._albums.clear()
        self._album_badges.clear()
        self._update_batch_controls()

    def _show_empty_state(self) -> None:
        self.results_list.hide()
        self.empty_box.show()
        self._update_batch_controls()

    def _populate_aggregate_rows(self) -> None:
        self.empty_box.hide()
        self.results_list.show()
        self._track_rows.clear()
        for idx, tr in enumerate(self._tracks):
            row = _AggregateTrackRow(idx, tr, self._quality, self.results_list)
            row.download_requested.connect(self._on_single_track_download)
            row.open_saved_requested.connect(lambda p: _open_local_path(Path(p)))
            row.checked_changed.connect(self._update_batch_controls)
            item = QListWidgetItem(self.results_list)
            sh = row.sizeHint()
            item.setSizeHint(sh.grownBy(QMargins(0, 0, 0, 6)))
            self.results_list.addItem(item)
            self.results_list.setItemWidget(item, row)
            self._track_rows.append(row)
        self._update_batch_controls()

    def _populate_cnhifi_rows(self) -> None:
        self.empty_box.hide()
        self.results_list.show()
        for idx, alb in enumerate(self._albums):
            badge = self._album_badges[idx] if idx < len(self._album_badges) else ""
            row = _CnhifiAlbumRow(idx, alb, badge, self.results_list)
            row.inspect_requested.connect(self._on_cnhifi_inspect)
            row.rolling_download_requested.connect(self._on_cnhifi_quick_rolling_download)
            item = QListWidgetItem(self.results_list)
            sh = row.sizeHint()
            item.setSizeHint(sh.grownBy(QMargins(0, 0, 0, 6)))
            self.results_list.addItem(item)
            self.results_list.setItemWidget(item, row)
        self._update_batch_controls()

    # ------------------------------------------------------------------
    # Batch Selection & Direct Multi-Tier Downloads (聚合)
    # ------------------------------------------------------------------
    def _update_batch_controls(self) -> None:
        show_batch = self._source == "aggregate" and bool(self._track_rows)
        self.select_all_chk.setVisible(show_batch)
        if not show_batch:
            self.batch_dl_btn.hide()
            return
        total_n = len(self._track_rows)
        checked_n = sum(1 for r in self._track_rows if r.chk.isChecked())
        self.select_all_chk.blockSignals(True)
        self.select_all_chk.setTristate(checked_n > 0 and checked_n < total_n)
        if checked_n == 0:
            self.select_all_chk.setCheckState(Qt.Unchecked)
        elif checked_n == total_n:
            self.select_all_chk.setCheckState(Qt.Checked)
        else:
            self.select_all_chk.setCheckState(Qt.PartiallyChecked)
        self.select_all_chk.blockSignals(False)
        self.batch_dl_btn.setVisible(checked_n > 0)
        self.batch_dl_btn.setText(f"批量下载选中 ({checked_n})")

    def _on_select_all_toggled(self, checked: bool) -> None:
        self.select_all_chk.setTristate(False)
        for row in self._track_rows:
            row.chk.blockSignals(True)
            row.chk.setChecked(checked)
            row.chk.blockSignals(False)
        self._update_batch_controls()

    def _on_single_track_download(self, row_index: int, quality_key: str) -> None:
        if not (0 <= row_index < len(self._tracks)):
            return
        self._start_aggregate_download_jobs([(row_index, self._tracks[row_index], quality_key)])

    def _on_batch_download_clicked(self) -> None:
        jobs: list[tuple[int, FreeMusicTrack, str]] = []
        for idx, row in enumerate(self._track_rows):
            if row.chk.isChecked() and idx < len(self._tracks):
                jobs.append((idx, self._tracks[idx], row.selected_quality()))
        if not jobs:
            return
        self._start_aggregate_download_jobs(jobs)

    def _start_aggregate_download_jobs(self, jobs: list[tuple[int, FreeMusicTrack, str]]) -> None:
        self._cancel_active_download(silent=True)
        stop_ev = threading.Event()
        self._dl_stop_event = stop_ev
        job_id = f"agg_{id(stop_ev)}"
        self._active_job_id = job_id
        dest = self._dest_dir
        total_jobs = len(jobs)

        self._show_progress_card(f"准备下载 {total_jobs} 首歌曲（保存到 {dest}）…", running=True)
        for row_idx, _tr, _q in jobs:
            if 0 <= row_idx < len(self._track_rows):
                self._track_rows[row_idx].set_downloading("排队中…")

        def _work(worker_stop):
            results: list[tuple[int, MD.MusicDownloadResult]] = []
            for pos, (r_idx, track, q_key) in enumerate(jobs, start=1):
                if stop_ev.is_set() or worker_stop():
                    break

                def _cb(done_b: int, tot_b: int, msg: str, _pos=pos, _tot=total_jobs, _t=track.title) -> None:
                    pct = int(done_b * 100 / tot_b) if tot_b > 0 else 0
                    self._dl_bridge.progress.emit(
                        job_id,
                        pct,
                        100,
                        f"[{_pos}/{_tot}] {_t} · {msg}",
                    )

                res = MD.download_aggregated_track(
                    track,
                    quality=q_key,
                    dest_dir=dest,
                    settings=self._settings,
                    hub=self._hub,
                    stop=lambda: stop_ev.is_set() or worker_stop(),
                    on_progress=_cb,
                )
                results.append((r_idx, res))
            return results

        w = FnWorker(_work, abandon=False)
        w.done.connect(lambda res, err, _jid=job_id: self._on_aggregate_jobs_done(res, err, _jid), Qt.QueuedConnection)
        self._dl_worker = w
        w.start()

    def _on_aggregate_jobs_done(self, results: Any, err: Any, job_id: str) -> None:
        if self._dl_worker is not None:
            release(self._dl_worker)
            self._dl_worker = None
        if job_id != self._active_job_id:
            return
        if err:
            self._finish_progress_card(f"下载异常：{err}", ok=False)
            return

        ok_count = 0
        fail_count = 0
        last_dir: Path | None = None
        for r_idx, dl_res in list(results or ()):
            if not isinstance(dl_res, MD.MusicDownloadResult):
                continue
            row = self._track_rows[r_idx] if 0 <= r_idx < len(self._track_rows) else None
            if dl_res.ok and dl_res.saved_paths:
                ok_count += 1
                last_dir = dl_res.saved_paths[0].parent
                if row is not None:
                    row.set_completed(dl_res.saved_paths[0], dl_res.quality_label)
            else:
                fail_count += 1
                if row is not None:
                    row.set_failed(dl_res.error or "下载失败")

        self._last_saved_dir = last_dir or self._dest_dir
        if ok_count and not fail_count:
            self._finish_progress_card(f"下载完成：成功保存 {ok_count} 首到 {self._last_saved_dir}", ok=True)
        elif ok_count:
            self._finish_progress_card(f"已完成 {ok_count} 首，{fail_count} 首失败（可在对应行重试）", ok=True)
        else:
            self._finish_progress_card("下载未成功，请切换音质或更换结果重试", ok=False)

    # ------------------------------------------------------------------
    # CNHiFi Album Inspection & Rolling Anti-Overflow Local Download
    # ------------------------------------------------------------------
    def _on_cnhifi_inspect(self, row_index: int) -> None:
        if not (0 <= row_index < len(self._albums)):
            return
        album = self._albums[row_index]
        self._fetch_cnhifi_detail_async(album, auto_download=False)

    def _on_cnhifi_quick_rolling_download(self, row_index: int) -> None:
        if not (0 <= row_index < len(self._albums)):
            return
        album = self._albums[row_index]
        self._fetch_cnhifi_detail_async(album, auto_download=True)

    def _fetch_cnhifi_detail_async(self, album: CatalogItem, *, auto_download: bool) -> None:
        if self._detail_worker is not None:
            disconnect_all(self._detail_worker.done)
            self._detail_worker.cancel()
            release(self._detail_worker)
            self._detail_worker = None

        self._active_detail_album = album
        self.status_lbl.setText(f"正在读取 CNHiFi 专辑详情与网盘镜像：{album.title}…")

        def _work(stop_fn):
            return MD.fetch_cnhifi_detail(album, stop=stop_fn)

        w = FnWorker(_work, abandon=True)
        w.done.connect(lambda res, err, _auto=auto_download: self._on_cnhifi_detail_done(res, err, _auto), Qt.QueuedConnection)
        self._detail_worker = w
        w.start()

    def _on_cnhifi_detail_done(self, detail: Any, err: Any, auto_download: bool) -> None:
        if self._detail_worker is not None:
            release(self._detail_worker)
            self._detail_worker = None
        if err:
            self.status_lbl.setText(f"读取 CNHiFi 详情失败：{err}")
            return
        if not isinstance(detail, HiResAlbumDetail):
            self.status_lbl.setText("未能解析 CNHiFi 专辑详情")
            return

        self._active_album_detail = detail
        self._populate_detail_panel(detail)

        if auto_download:
            if not detail.mirrors:
                self.status_lbl.setText(
                    detail.vip_note or "请先点击右上角「CNHiFi 账号」登录后再启动滚动防爆下载"
                )
                return
            self._start_cnhifi_rolling_download(detail, selected_indices=None, preferred_platforms=())

    def _populate_detail_panel(self, detail: HiResAlbumDetail) -> None:
        self.detail_title_lbl.setText(detail.title)
        self.detail_spec_lbl.setText(detail.spec_badge or "Hi-Res")
        self.detail_spec_lbl.setVisible(bool(detail.spec_badge))

        self.mirror_combo.clear()
        for m in detail.mirrors:
            extras: list[str] = []
            if m.access_code:
                extras.append(f"提取码:{m.access_code}")
            if m.unzip_password:
                extras.append("含解压密码")
            label = f"{m.platform_label}" + (f"（{' · '.join(extras)}）" if extras else "")
            self.mirror_combo.addItem(label, m)

        has_mirrors = bool(detail.mirrors)
        self.copy_mirror_btn.setEnabled(has_mirrors)
        self.detail_rolling_dl_btn.setEnabled(has_mirrors)

        if has_mirrors:
            self.detail_hint_lbl.setText(
                "滚动防爆下载：逐首临时转存网盘 → 下载到本地音乐文件夹 → 立即删除云端临时转存（ZIP 专辑自动 Range 逐首切片落盘），零占网盘空间。"
            )
        elif detail.vip_required:
            self.detail_hint_lbl.setText(
                detail.vip_note or "该专辑网盘镜像需要登录 CNHiFi 会员账号后显示；点击上方「CNHiFi 账号」即可登录。"
            )
        else:
            self.detail_hint_lbl.setText("该专辑暂未检测到网盘镜像链接。")

        self.detail_tracks_list.clear()
        for t in detail.tracks:
            item = QListWidgetItem(f"{t.index:02d}. {t.title}")
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Checked)
            self.detail_tracks_list.addItem(item)
        self.detail_tracks_list.setVisible(bool(detail.tracks))

        self.detail_panel.show()
        self.status_lbl.setText(
            f"已加载「{detail.title}」· {len(detail.mirrors)} 个网盘镜像 · {len(detail.tracks)} 首曲目"
        )

    def _hide_detail_panel(self) -> None:
        self.detail_panel.hide()
        self._active_album_detail = None

    def _copy_selected_mirror(self) -> None:
        m = self.mirror_combo.currentData()
        if m is None:
            return
        parts = [str(getattr(m, "url", "") or "").strip()]
        code = str(getattr(m, "access_code", "") or "").strip()
        pwd = str(getattr(m, "unzip_password", "") or "").strip()
        if code:
            parts.append(f"提取码：{code}")
        if pwd:
            parts.append(f"解压密码：{pwd}")
        text = " ".join(p for p in parts if p)
        cb = QGuiApplication.clipboard()
        if cb is not None:
            cb.setText(text)
        self.status_lbl.setText("已复制网盘链接与提取码到剪贴板")

    def _start_detail_rolling_download(self) -> None:
        detail = self._active_album_detail
        if detail is None or not detail.mirrors:
            return
        selected: list[int] = []
        if self.detail_tracks_list.count() > 0:
            for i in range(self.detail_tracks_list.count()):
                it = self.detail_tracks_list.item(i)
                if it is not None and it.checkState() == Qt.Checked:
                    selected.append(i)
        chosen_mirror = self.mirror_combo.currentData()
        pref = (str(getattr(chosen_mirror, "platform", "") or ""),) if chosen_mirror is not None else ()
        self._start_cnhifi_rolling_download(
            detail,
            selected_indices=(selected if selected else None),
            preferred_platforms=tuple(p for p in pref if p),
        )

    def _start_cnhifi_rolling_download(
        self,
        detail: HiResAlbumDetail,
        *,
        selected_indices: list[int] | None,
        preferred_platforms: tuple[str, ...],
    ) -> None:
        self._cancel_active_download(silent=True)
        stop_ev = threading.Event()
        self._dl_stop_event = stop_ev
        job_id = f"cnhifi_{id(stop_ev)}"
        self._active_job_id = job_id
        dest = self._dest_dir

        self._show_progress_card(f"正在启动滚动防爆下载：{detail.title}（零占网盘空间）…", running=True)

        def _work(worker_stop):
            def _cb(done_t: int, tot_t: int, cur_b: int, tot_b: int, msg: str) -> None:
                if tot_t > 0:
                    base_pct = int(done_t * 100 / tot_t)
                    if tot_b > 0 and done_t < tot_t:
                        base_pct = min(99, int(((done_t + min(1.0, cur_b / tot_b)) * 100) / tot_t))
                    self._dl_bridge.progress.emit(job_id, base_pct, 100, msg)
                elif tot_b > 0:
                    self._dl_bridge.progress.emit(job_id, min(99, int(cur_b * 100 / tot_b)), 100, msg)
                else:
                    self._dl_bridge.progress.emit(job_id, 0, 0, msg)

            return MD.download_cnhifi_album_rolling(
                detail,
                dest_dir=dest,
                selected_indices=selected_indices,
                preferred_platforms=preferred_platforms,
                settings=self._settings,
                stop=lambda: stop_ev.is_set() or worker_stop(),
                on_progress=_cb,
            )

        w = FnWorker(_work, abandon=False)
        w.done.connect(lambda res, err, _jid=job_id: self._on_cnhifi_rolling_done(res, err, _jid), Qt.QueuedConnection)
        self._dl_worker = w
        w.start()

    def _on_cnhifi_rolling_done(self, res: Any, err: Any, job_id: str) -> None:
        if self._dl_worker is not None:
            release(self._dl_worker)
            self._dl_worker = None
        if job_id != self._active_job_id:
            return
        if err:
            self._finish_progress_card(f"滚动防爆下载异常：{err}", ok=False)
            return
        if not isinstance(res, MD.MusicDownloadResult):
            self._finish_progress_card("滚动防爆下载未返回有效结果", ok=False)
            return

        if res.ok and res.saved_paths:
            self._last_saved_dir = res.dest_dir or res.saved_paths[0].parent
            self._finish_progress_card(
                f"滚动防爆下载完成：已保存 {len(res.saved_paths)} 首无损音轨到 {self._last_saved_dir}（云盘临时文件已清理）",
                ok=True,
            )
            return

        if res.cancelled:
            self._finish_progress_card("已取消滚动防爆下载", ok=False)
            return

        hint_tail = ""
        if res.login_hint == "cnhifi":
            hint_tail = "（请点击上方「CNHiFi 账号」登录）"
        elif res.login_hint:
            hint_tail = "（请点击上方「网盘账号」登录对应网盘）"
        self._finish_progress_card(f"{res.error or '滚动防爆下载失败'}{hint_tail}", ok=False)

    # ------------------------------------------------------------------
    # Bottom Download Progress Strip (Zero Playback!)
    # ------------------------------------------------------------------
    def _show_progress_card(self, text: str, *, running: bool) -> None:
        self.dl_status_lbl.setText(text)
        self.dl_progress.setRange(0, 0 if running else 100)
        self.dl_action_btn.setText("取消" if running else "关闭")
        self.dl_open_btn.setVisible(not running)
        self.progress_bar_card.show()

    def _on_download_progress_ui(self, job_id: str, cur: int, total: int, text: str) -> None:
        if job_id != self._active_job_id:
            return
        self.dl_status_lbl.setText(text)
        if total > 0:
            self.dl_progress.setRange(0, total)
            self.dl_progress.setValue(max(0, min(cur, total)))
        else:
            self.dl_progress.setRange(0, 0)

    def _finish_progress_card(self, text: str, *, ok: bool) -> None:
        self.dl_status_lbl.setText(text)
        self.dl_progress.setRange(0, 100)
        self.dl_progress.setValue(100 if ok else 0)
        self.dl_action_btn.setText("关闭")
        self.dl_open_btn.setVisible(ok)
        self.progress_bar_card.show()

    def _on_progress_action_clicked(self) -> None:
        if self._dl_worker is not None:
            self._cancel_active_download(silent=False)
        else:
            self.progress_bar_card.hide()

    def _cancel_active_download(self, *, silent: bool) -> None:
        if self._dl_stop_event is not None:
            self._dl_stop_event.set()
        if self._dl_worker is not None:
            disconnect_all(self._dl_worker.done)
            self._dl_worker.cancel()
            release(self._dl_worker)
            self._dl_worker = None
        if not silent:
            self._finish_progress_card("已取消当前下载任务", ok=False)


__all__ = ["MusicHubPage", "VISIBLE_MUSIC_SOURCES"]
