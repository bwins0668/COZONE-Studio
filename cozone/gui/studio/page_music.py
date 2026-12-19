"""Pure Multi-Platform Aggregate Music Downloader Page for COZONE Studio.

CNHiFi and all audio playback / acoustic console features have been completely removed.
Provides a fast, zero-clutter aggregate music downloader:
- Single search bar supporting song/artist/album queries AND direct NetEase / QQ Music
  playlist & album URLs, with fast first-wave streaming results.
- Platform filter pills (全部 / QQ音乐 / 网易云 / 酷狗 / 酷我 / 咪咕).
- 5 selectable audio quality tiers (128k / 320k / 无损 FLAC / Hi-Res 母带 / 臻品母带).
- True concurrent multi-track download queue (3 parallel workers) where clicking
  additional tracks appends smoothly without cancelling in-flight downloads.
- Per-row live progress bar, real-time MB/s speed, transparent downgrade indicator,
  automatic FLAC/MP3 title+artist+album+cover tagging, individual cancel/retry,
  and one-click Windows Explorer file reveal.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import threading

import shiboken6
from PySide6.QtCore import Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QFont, QMouseEvent
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ...core import music_downloader as MD
from ...core.free_music_hub import FreeMusicTrack
from ...core.search_history_store import shared_search_history_store, should_record_query
from ...core.settings import app_dir as _cozone_app_dir
from .theme import mono_font, studio_theme
from .widgets import _bind_theme_changed

_PREFS_FILENAME = "music_downloader_prefs.json"
_QUICK_SEED_QUERIES: tuple[str, ...] = (
    "周杰伦 晴天",
    "陈奕迅 十年",
    "蔡琴 渡口",
    "林俊杰 江南",
    "Beyond 海阔天空",
    "王菲 红豆",
)


def _compact_path_label(path: Path, max_chars: int = 22) -> str:
    raw = str(path)
    if len(raw) <= max_chars:
        return raw
    parts = path.parts
    if len(parts) >= 2:
        tail = str(Path(*parts[-2:]))
        if len(tail) + 2 <= max_chars:
            return f"…/{tail}"
    name = path.name or raw
    if len(name) + 2 <= max_chars:
        return f"…/{name}"
    return "…" + raw[-(max_chars - 1) :]


def _open_folder_in_explorer(folder: Path) -> None:
    try:
        folder.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))
    except Exception:  # noqa: BLE001
        pass


def _reveal_file_in_explorer(file_path: Path) -> None:
    try:
        p = Path(file_path)
        if not p.exists():
            _open_folder_in_explorer(p.parent)
            return
        if sys.platform == "win32":
            subprocess.Popen(["explorer", f"/select,{os.path.normpath(str(p))}"])
        elif sys.platform == "darwin":
            subprocess.Popen(["open", "-R", str(p)])
        else:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(p.parent)))
    except Exception:  # noqa: BLE001
        _open_folder_in_explorer(Path(file_path).parent)


class _AggregateTrackRow(QFrame):
    """Single aggregate track row with live inline progress, quality selector & action button."""

    download_requested = Signal(str, str)  # track_id, quality_key
    cancel_requested = Signal(str)         # task_id
    reveal_requested = Signal(str)         # file_path
    selection_changed = Signal()

    def __init__(
        self,
        index: int,
        track: FreeMusicTrack,
        *,
        default_quality: str,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.row_index = index
        self.track = track
        self.track_id = track.track_id
        self._task_id: str = ""
        self._state: str = "idle"  # idle | queued | resolving | downloading | tagging | done | skipped | failed | cancelled
        self._saved_path: str = ""
        self._user_overrode_quality: bool = False

        self.setObjectName("musicDlTrackRow")
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.setMinimumHeight(58)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 8, 12, 8)
        lay.setSpacing(10)

        self.check = QCheckBox(self)
        self.check.setObjectName("musicDlRowCheck")
        self.check.setToolTip("勾选用于批量下载")
        self.check.stateChanged.connect(lambda _s: self.selection_changed.emit())
        lay.addWidget(self.check, 0, Qt.AlignVCenter)

        self.idx_lbl = QLabel(f"{index + 1:02d}", self)
        self.idx_lbl.setObjectName("musicDlRowIdx")
        self.idx_lbl.setFont(mono_font(9.0))
        self.idx_lbl.setFixedWidth(26)
        self.idx_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        lay.addWidget(self.idx_lbl, 0, Qt.AlignVCenter)

        # Title + artist/album/source metadata
        info_col = QVBoxLayout()
        info_col.setContentsMargins(0, 0, 0, 0)
        info_col.setSpacing(3)

        self.title_lbl = QLabel(track.title or "未知歌曲", self)
        self.title_lbl.setObjectName("musicDlRowTitle")
        self.title_lbl.setTextFormat(Qt.PlainText)
        tf = QFont(self.title_lbl.font())
        tf.setWeight(QFont.Weight.DemiBold)
        self.title_lbl.setFont(tf)
        self.title_lbl.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.title_lbl.setToolTip(f"{track.artist} - {track.title}" if track.artist else track.title)
        info_col.addWidget(self.title_lbl)

        sub_parts = [p for p in (track.artist, track.album, track.source_label or track.source) if p]
        self.sub_lbl = QLabel(" · ".join(sub_parts) or "聚合源", self)
        self.sub_lbl.setObjectName("musicDlRowSub")
        self.sub_lbl.setTextFormat(Qt.PlainText)
        self.sub_lbl.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        info_col.addWidget(self.sub_lbl)
        lay.addLayout(info_col, 1)

        # Inline live progress & state feedback column (only shown once interacted with)
        self.state_box = QWidget(self)
        self.state_box.setObjectName("musicDlRowStateBox")
        self.state_box.setMinimumWidth(168)
        self.state_box.setMaximumWidth(250)
        self.state_box.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        st_lay = QVBoxLayout(self.state_box)
        st_lay.setContentsMargins(4, 2, 4, 2)
        st_lay.setSpacing(6)

        self.state_lbl = QLabel("", self.state_box)
        self.state_lbl.setObjectName("musicDlRowStateLbl")
        self.state_lbl.setTextFormat(Qt.PlainText)
        self.state_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        st_lay.addWidget(self.state_lbl)

        self.row_progress = QProgressBar(self.state_box)
        self.row_progress.setObjectName("musicDlRowProgress")
        self.row_progress.setFixedHeight(6)
        self.row_progress.setTextVisible(False)
        self.row_progress.setRange(0, 100)
        self.row_progress.hide()
        st_lay.addWidget(self.row_progress)

        self.state_box.hide()
        lay.addWidget(self.state_box, 0, Qt.AlignVCenter)

        self.dur_lbl = QLabel(MD.format_duration(track.duration_s), self)
        self.dur_lbl.setObjectName("musicDlRowDur")
        self.dur_lbl.setFont(mono_font(9.0))
        self.dur_lbl.setFixedWidth(48)
        self.dur_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        lay.addWidget(self.dur_lbl, 0, Qt.AlignVCenter)

        self.quality_combo = QComboBox(self)
        self.quality_combo.setObjectName("musicDlRowQuality")
        self.quality_combo.setMinimumWidth(116)
        self.quality_combo.setMinimumHeight(30)
        self.quality_combo.setCursor(Qt.PointingHandCursor)
        for q_key, q_label, _short in MD.MUSIC_QUALITY_TIERS:
            self.quality_combo.addItem(q_label, q_key)
        self.set_quality(default_quality, is_global_sync=True)
        self.quality_combo.activated.connect(self._on_quality_activated)
        lay.addWidget(self.quality_combo, 0, Qt.AlignVCenter)

        self.dl_btn = QPushButton("下载", self)
        self.dl_btn.setObjectName("musicDlRowBtn")
        self.dl_btn.setMinimumWidth(78)
        self.dl_btn.setMinimumHeight(30)
        self.dl_btn.setCursor(Qt.PointingHandCursor)
        self.dl_btn.clicked.connect(self._on_action_clicked)
        lay.addWidget(self.dl_btn, 0, Qt.AlignVCenter)

    def _on_quality_activated(self, _index: int) -> None:
        self._user_overrode_quality = True

    def selected_quality(self) -> str:
        return MD.normalize_quality(str(self.quality_combo.currentData() or MD.DEFAULT_DOWNLOAD_QUALITY))

    def set_quality(self, quality: str, *, is_global_sync: bool = False) -> None:
        if is_global_sync and self._user_overrode_quality:
            return
        q = MD.normalize_quality(quality)
        for i in range(self.quality_combo.count()):
            if self.quality_combo.itemData(i) == q:
                self.quality_combo.setCurrentIndex(i)
                break

    def _on_action_clicked(self) -> None:
        if self._state in ("queued", "resolving", "downloading", "tagging") and self._task_id:
            self.cancel_requested.emit(self._task_id)
        elif self._state in ("done", "skipped") and self._saved_path:
            self.reveal_requested.emit(self._saved_path)
        else:
            self.download_requested.emit(self.track_id, self.selected_quality())

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.LeftButton:
            if self._state in ("done", "skipped") and self._saved_path:
                self.reveal_requested.emit(self._saved_path)
            elif self._state in ("idle", "failed", "cancelled"):
                self.download_requested.emit(self.track_id, self.selected_quality())
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def apply_snapshot(self, snap: MD.DownloadTaskSnapshot) -> None:
        self._task_id = snap.task_id
        self._state = snap.state
        self.state_box.show()

        if snap.result is not None and snap.result.saved_paths:
            self._saved_path = str(snap.result.saved_paths[0])

        if snap.state == "queued":
            self.state_lbl.setProperty("tone", "muted")
            self.state_lbl.setText("排队中…")
            self.row_progress.setRange(0, 0)
            self.row_progress.show()
            self.dl_btn.setText("取消")
            self.dl_btn.setProperty("tone", "cancel")
            self.quality_combo.setEnabled(False)
        elif snap.state in ("resolving", "tagging"):
            self.state_lbl.setProperty("tone", "accent")
            self.state_lbl.setText(snap.stage_text or "解析中…")
            self.row_progress.setRange(0, 0)
            self.row_progress.show()
            self.dl_btn.setText("取消")
            self.dl_btn.setProperty("tone", "cancel")
            self.quality_combo.setEnabled(False)
        elif snap.state == "downloading":
            self.state_lbl.setProperty("tone", "accent")
            self.state_lbl.setText(snap.stage_text or "下载中…")
            if snap.total_bytes > 0:
                self.row_progress.setRange(0, 100)
                self.row_progress.setValue(snap.progress_pct)
            else:
                self.row_progress.setRange(0, 0)
            self.row_progress.show()
            self.dl_btn.setText("取消")
            self.dl_btn.setProperty("tone", "cancel")
            self.quality_combo.setEnabled(False)
        elif snap.state in ("done", "skipped"):
            is_down = bool(snap.result is not None and snap.result.downgraded)
            self.state_lbl.setProperty("tone", "warn" if is_down else "ok")
            self.state_lbl.setText(snap.stage_text or "已完成")
            self.state_lbl.setToolTip(self._saved_path or snap.stage_text)
            self.row_progress.setRange(0, 100)
            self.row_progress.setValue(100)
            self.row_progress.hide()
            self.dl_btn.setText("定位文件")
            self.dl_btn.setProperty("tone", "done")
            self.quality_combo.setEnabled(True)
        elif snap.state == "failed":
            self.state_lbl.setProperty("tone", "danger")
            err_txt = snap.stage_text or "下载失败"
            self.state_lbl.setText(err_txt[:26] + ("…" if len(err_txt) > 26 else ""))
            self.state_lbl.setToolTip(err_txt)
            self.row_progress.hide()
            self.dl_btn.setText("重试")
            self.dl_btn.setProperty("tone", "retry")
            self.quality_combo.setEnabled(True)
        else:  # cancelled
            self.state_lbl.setProperty("tone", "muted")
            self.state_lbl.setText("已取消")
            self.row_progress.hide()
            self.dl_btn.setText("重试")
            self.dl_btn.setProperty("tone", "idle")
            self.quality_combo.setEnabled(True)

        for w in (self.state_lbl, self.dl_btn):
            w.style().unpolish(w)
            w.style().polish(w)


class MusicHubPage(QWidget):
    """Pure Multi-Platform Aggregate Music Downloader Studio Page (CNHiFi-free)."""

    music_state_changed = Signal()
    section_changed = Signal(str)

    # Internal thread-safe UI dispatch signals
    _sig_search_first_wave = Signal(int, object)     # gen, tuple[FreeMusicTrack, ...]
    _sig_search_done = Signal(int, object, str)      # gen, MusicSearchResult | None, err
    _sig_task_update = Signal(object)                # DownloadTaskSnapshot
    _sig_summary_update = Signal(object)             # QueueSummary

    def __init__(self, host_obj, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._host = host_obj
        self._closed = False
        self._source: str = "aggregate"
        self._platform_filter: str = "all"
        self._prefs_data: dict[str, object] = self._load_prefs()

        saved_q = str(self._prefs_data.get("default_quality", MD.DEFAULT_DOWNLOAD_QUALITY) or "")
        self._quality: str = MD.normalize_quality(saved_q)
        self._organize_by_artist: bool = bool(self._prefs_data.get("organize_by_artist", False))

        saved_dir = str(self._prefs_data.get("download_dir", "") or "").strip()
        if saved_dir and Path(saved_dir).parent.exists():
            self._download_dir: Path = Path(saved_dir)
        else:
            self._download_dir = MD.default_music_download_dir(getattr(host_obj, "s", None))

        # Search state
        self._search_gen: int = 0
        self._search_stop: threading.Event | None = None
        self._last_query: str = ""
        self._all_tracks: list[FreeMusicTrack] = []
        self._source_counts: dict[str, int] = {}
        self._track_rows: dict[str, _AggregateTrackRow] = {}
        self._track_snapshots: dict[str, MD.DownloadTaskSnapshot] = {}

        # Concurrent download queue (3 parallel workers)
        self._queue = MD.AggregateDownloadQueue(
            max_workers=MD.DEFAULT_CONCURRENT_DOWNLOADS,
            proxy_getter=self._proxy_for_sites,
            on_task_update=self._emit_task_update_threadsafe,
            on_summary_update=self._emit_summary_update_threadsafe,
        )

        self.setObjectName("musicDownloaderPage")
        self._build_ui()

        self._sig_search_first_wave.connect(self._on_search_first_wave, Qt.QueuedConnection)
        self._sig_search_done.connect(self._on_search_done, Qt.QueuedConnection)
        self._sig_task_update.connect(self._on_task_update, Qt.QueuedConnection)
        self._sig_summary_update.connect(self._on_summary_update, Qt.QueuedConnection)

        self._unbind_theme = _bind_theme_changed(self, "_apply_theme")
        self._apply_theme()
        self._refresh_empty_chips()

    # ------------------------------------------------------------------ Window & public API
    def is_playing(self) -> bool:
        return False

    def pause_if_playing(self) -> None:
        return None

    def now_playing_summary(self) -> dict[str, object]:
        return {
            "playing": False,
            "paused": False,
            "title": "",
            "artist": "",
            "album": "",
            "source_label": "",
            "badge_text": "",
            "error": "",
        }

    def active_section(self) -> str:
        return "music_discover"

    def open_section(self, _section: str = "music_discover", *, animate: bool = True) -> None:
        del animate
        self.section_changed.emit("music_discover")
        if hasattr(self, "search_input") and shiboken6.isValid(self.search_input):
            self.search_input.setFocus()

    @property
    def search_edit(self) -> QLineEdit:
        return self.search_input

    def current_source(self) -> str:
        return "aggregate"

    def set_source(self, _source: str) -> None:
        self._source = "aggregate"

    # ------------------------------------------------------------------ Prefs persistence (app_dir isolated)
    def _prefs_path(self) -> Path:
        return _cozone_app_dir() / _PREFS_FILENAME

    def _load_prefs(self) -> dict[str, object]:
        try:
            p = self._prefs_path()
            if p.is_file():
                data = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
        except Exception:  # noqa: BLE001
            pass
        return {}

    def _save_pref(self, key: str, value: object) -> None:
        self._prefs_data[key] = value
        try:
            p = self._prefs_path()
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._prefs_data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, p)
        except Exception:  # noqa: BLE001
            pass

    def selected_quality(self) -> str:
        return self._quality

    def set_selected_quality(self, quality: str, *, persist: bool = True) -> None:
        q = MD.normalize_quality(quality)
        self._quality = q
        if persist:
            self._save_pref("default_quality", q)
        if hasattr(self, "quality_combo") and shiboken6.isValid(self.quality_combo):
            for i in range(self.quality_combo.count()):
                if self.quality_combo.itemData(i) == q:
                    self.quality_combo.blockSignals(True)
                    self.quality_combo.setCurrentIndex(i)
                    self.quality_combo.blockSignals(False)
                    break
        for row in self._track_rows.values():
            if shiboken6.isValid(row):
                row.set_quality(q, is_global_sync=True)

    def selected_platform_filter(self) -> str:
        return self._platform_filter

    def set_platform_filter(self, platform: str) -> None:
        p = str(platform or "all").strip().lower() or "all"
        self._platform_filter = p
        self._update_filter_pills_checked()
        self._rebuild_visible_rows()

    def set_organize_by_artist(self, enabled: bool) -> None:
        self._organize_by_artist = bool(enabled)
        self._save_pref("organize_by_artist", self._organize_by_artist)
        if hasattr(self, "artist_folder_chk") and shiboken6.isValid(self.artist_folder_chk):
            self.artist_folder_chk.blockSignals(True)
            self.artist_folder_chk.setChecked(self._organize_by_artist)
            self.artist_folder_chk.blockSignals(False)

    def download_dir(self) -> Path:
        return self._download_dir

    def set_download_dir(self, path: str | Path, *, persist: bool = True) -> None:
        clean = str(path or "").strip()
        if not clean:
            return
        self._download_dir = Path(clean)
        if persist:
            self._save_pref("download_dir", str(self._download_dir))
        if hasattr(self, "dir_btn") and shiboken6.isValid(self.dir_btn):
            self.dir_btn.setText(f"保存至：{_compact_path_label(self._download_dir)}")
            self.dir_btn.setToolTip("更改音乐下载目录")

    def search_keyword(self, keyword: str, *, auto_play: bool = False) -> None:
        del auto_play
        text = str(keyword or "").strip()
        if not text:
            if hasattr(self, "search_input") and shiboken6.isValid(self.search_input):
                self.search_input.setFocus()
            return
        self.search_input.setText(text)
        self._on_search_clicked()

    def _proxy_for_sites(self) -> str | None:
        s = getattr(self._host, "s", None)
        if s is not None and callable(getattr(s, "proxy_for", None)):
            try:
                return s.proxy_for("sites")
            except Exception:  # noqa: BLE001
                return None
        return None

    def _toast(self, msg: str) -> None:
        sig = getattr(self._host, "toast_requested", None)
        if sig is not None:
            try:
                sig.emit(str(msg))
            except Exception:  # noqa: BLE001
                pass

    def _open_music_sources(self) -> None:
        """Open 音乐来源管理 so QingTing music.json lines can be enabled/imported."""
        from ...core.aggregation_sources import SourceStore
        from ..aggregation_sources_dialog import AggregationSourcesDialog

        dlg = None
        accepted = False
        try:
            store = SourceStore(_cozone_app_dir())
            proxy = self._proxy_for_sites()
            try:
                dlg = AggregationSourcesDialog(
                    self, kind="music", store=store, proxy=proxy, restrict_music_to_qing=False
                )
            except TypeError as exc:
                if "restrict_music_to_qing" not in str(exc):
                    raise
                dlg = AggregationSourcesDialog(self, kind="music", store=store, proxy=proxy)
            accepted = dlg.exec() == QDialog.Accepted
        except Exception as exc:  # noqa: BLE001
            self._toast(f"无法打开音源管理：{exc}")
            return
        finally:
            if dlg is not None:
                try:
                    if hasattr(dlg, "shutdown"):
                        dlg.shutdown()
                except Exception:  # noqa: BLE001
                    pass
                try:
                    dlg.deleteLater()
                except Exception:  # noqa: BLE001
                    pass
        if accepted:
            self._toast("音源设置已保存，正在刷新当前搜索")
            kw = str(getattr(self, "_last_query", "") or self.search_input.text()).strip()
            if kw:
                self._start_search(kw)

    # ------------------------------------------------------------------ UI Construction
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(20, 16, 20, 14)
        root.setSpacing(12)

        # Top Search & Controls Card
        self.search_card = QFrame(self)
        self.search_card.setObjectName("musicDlSearchCard")
        sc_lay = QVBoxLayout(self.search_card)
        sc_lay.setContentsMargins(16, 14, 16, 12)
        sc_lay.setSpacing(10)

        # Title + Destination Row
        head_row = QHBoxLayout()
        head_row.setContentsMargins(0, 0, 0, 0)
        head_row.setSpacing(10)

        title_col = QVBoxLayout()
        title_col.setContentsMargins(0, 0, 0, 0)
        title_col.setSpacing(2)

        self.page_title_lbl = QLabel("音乐下载器", self.search_card)
        self.page_title_lbl.setObjectName("musicDlPageTitle")
        tf = QFont(self.page_title_lbl.font())
        tf.setPointSizeF(max(13.0, tf.pointSizeF() + 3.0))
        tf.setWeight(QFont.Weight.DemiBold)
        self.page_title_lbl.setFont(tf)
        title_col.addWidget(self.page_title_lbl)

        self.page_sub_lbl = QLabel(
            "多平台聚合搜歌 · 支持歌单链接 · 5 档音质并发直下本地",
            self.search_card,
        )
        self.page_sub_lbl.setObjectName("musicDlPageSub")
        self.page_sub_lbl.setWordWrap(True)
        title_col.addWidget(self.page_sub_lbl)
        head_row.addLayout(title_col, 1)

        self.sources_btn = QPushButton("音源管理", self.search_card)
        self.sources_btn.setObjectName("musicDlSourcesBtn")
        self.sources_btn.setMinimumHeight(30)
        self.sources_btn.setCursor(Qt.PointingHandCursor)
        self.sources_btn.setToolTip("管理音乐来源与青听音源")
        self.sources_btn.clicked.connect(self._open_music_sources)
        head_row.addWidget(self.sources_btn, 0, Qt.AlignVCenter)

        self.dir_btn = QPushButton(f"保存至：{_compact_path_label(self._download_dir)}", self.search_card)
        self.dir_btn.setObjectName("musicDlDirBtn")
        self.dir_btn.setMinimumHeight(30)
        self.dir_btn.setCursor(Qt.PointingHandCursor)
        self.dir_btn.setToolTip("更改音乐下载目录")
        self.dir_btn.clicked.connect(self._choose_download_dir)
        head_row.addWidget(self.dir_btn, 0, Qt.AlignVCenter)

        self.open_dir_btn = QPushButton("打开目录", self.search_card)
        self.open_dir_btn.setObjectName("musicDlOpenDirBtn")
        self.open_dir_btn.setMinimumHeight(30)
        self.open_dir_btn.setCursor(Qt.PointingHandCursor)
        self.open_dir_btn.clicked.connect(lambda: _open_folder_in_explorer(self._download_dir))
        head_row.addWidget(self.open_dir_btn, 0, Qt.AlignVCenter)
        sc_lay.addLayout(head_row)

        # Primary Search Input + Quality Selector + Search CTA
        search_row = QHBoxLayout()
        search_row.setContentsMargins(0, 0, 0, 0)
        search_row.setSpacing(8)

        self.search_input = QLineEdit(self.search_card)
        self.search_input.setObjectName("musicDlSearchEdit")
        self.search_input.setAccessibleName("搜索歌曲、歌手或歌单链接")
        self.search_input.setMinimumHeight(38)
        self.search_input.setClearButtonEnabled(True)
        self.search_input.setPlaceholderText("")
        self.search_input.returnPressed.connect(self._on_search_clicked)
        search_row.addWidget(self.search_input, 1)

        self.quality_combo = QComboBox(self.search_card)
        self.quality_combo.setObjectName("musicDlQualityCombo")
        self.quality_combo.setMinimumWidth(148)
        self.quality_combo.setMinimumHeight(38)
        self.quality_combo.setCursor(Qt.PointingHandCursor)
        self.quality_combo.setToolTip("默认下载音质，单曲可另选")
        for q_key, q_label, _short in MD.MUSIC_QUALITY_TIERS:
            self.quality_combo.addItem(q_label, q_key)
        self.quality_combo.currentIndexChanged.connect(self._on_global_quality_changed)
        search_row.addWidget(self.quality_combo, 0, Qt.AlignVCenter)

        self.search_btn = QPushButton("搜索", self.search_card)
        self.search_btn.setObjectName("musicDlSearchBtn")
        self.search_btn.setMinimumWidth(86)
        self.search_btn.setMinimumHeight(38)
        self.search_btn.setCursor(Qt.PointingHandCursor)
        self.search_btn.clicked.connect(self._on_search_clicked)
        search_row.addWidget(self.search_btn, 0, Qt.AlignVCenter)
        sc_lay.addLayout(search_row)

        # Platform Filter + Batch Actions Bar
        util_row = QHBoxLayout()
        util_row.setContentsMargins(0, 2, 0, 0)
        util_row.setSpacing(6)

        self.status_lbl = QLabel("输入歌名、歌手或歌单链接即可搜索并并发下载", self.search_card)
        self.status_lbl.setObjectName("musicDlStatusLbl")
        self.status_lbl.setTextFormat(Qt.PlainText)
        util_row.addWidget(self.status_lbl, 0, Qt.AlignVCenter)

        self.filter_bar = QWidget(self.search_card)
        fb_lay = QHBoxLayout(self.filter_bar)
        fb_lay.setContentsMargins(6, 0, 0, 0)
        fb_lay.setSpacing(4)
        self._filter_btns: dict[str, QPushButton] = {}
        for p_key, p_label in MD.AGGREGATE_PLATFORM_FILTERS:
            btn = QPushButton(p_label, self.filter_bar)
            btn.setObjectName("musicDlFilterPill")
            btn.setCheckable(True)
            btn.setChecked(p_key == "all")
            btn.setMinimumHeight(26)
            btn.setCursor(Qt.PointingHandCursor)
            btn.clicked.connect(lambda _c=False, k=p_key: self.set_platform_filter(k))
            fb_lay.addWidget(btn)
            self._filter_btns[p_key] = btn
        self.filter_bar.hide()
        util_row.addWidget(self.filter_bar, 0, Qt.AlignVCenter)

        util_row.addStretch(1)

        self.artist_folder_chk = QCheckBox("按歌手建目录", self.search_card)
        self.artist_folder_chk.setObjectName("musicDlArtistDirChk")
        self.artist_folder_chk.setChecked(self._organize_by_artist)
        self.artist_folder_chk.setToolTip("按歌手自动建子目录归类")
        self.artist_folder_chk.toggled.connect(self.set_organize_by_artist)
        util_row.addWidget(self.artist_folder_chk, 0, Qt.AlignVCenter)

        self.select_all_btn = QPushButton("全选", self.search_card)
        self.select_all_btn.setObjectName("musicDlUtilBtn")
        self.select_all_btn.setMinimumHeight(28)
        self.select_all_btn.setCursor(Qt.PointingHandCursor)
        self.select_all_btn.clicked.connect(self._toggle_select_all)
        self.select_all_btn.hide()
        util_row.addWidget(self.select_all_btn, 0, Qt.AlignVCenter)

        self.batch_dl_btn = QPushButton("批量下载", self.search_card)
        self.batch_dl_btn.setObjectName("musicDlBatchBtn")
        self.batch_dl_btn.setMinimumHeight(28)
        self.batch_dl_btn.setCursor(Qt.PointingHandCursor)
        self.batch_dl_btn.clicked.connect(self._download_selected_tracks)
        self.batch_dl_btn.hide()
        util_row.addWidget(self.batch_dl_btn, 0, Qt.AlignVCenter)
        sc_lay.addLayout(util_row)

        root.addWidget(self.search_card, 0)

        # Results Scroll Area
        self.results_scroll = QScrollArea(self)
        self.results_scroll.setObjectName("musicDlResultsScroll")
        self.results_scroll.setWidgetResizable(True)
        self.results_scroll.setFrameShape(QFrame.NoFrame)

        self.results_container = QWidget(self.results_scroll)
        self.results_container.setObjectName("musicDlResultsContainer")
        self.results_lay = QVBoxLayout(self.results_container)
        self.results_lay.setContentsMargins(0, 2, 0, 8)
        self.results_lay.setSpacing(6)

        # Clean Idle / Empty Onboarding Panel (quick history + seed chips)
        self.empty_panel = QFrame(self.results_container)
        self.empty_panel.setObjectName("musicDlEmptyPanel")
        self.empty_panel.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Minimum)
        ep_lay = QVBoxLayout(self.empty_panel)
        ep_lay.setContentsMargins(24, 28, 24, 30)
        ep_lay.setSpacing(14)
        ep_lay.setAlignment(Qt.AlignTop | Qt.AlignHCenter)

        self.empty_title_lbl = QLabel("搜索歌曲或粘贴歌单链接开始下载", self.empty_panel)
        self.empty_title_lbl.setObjectName("musicDlEmptyTitle")
        etf = QFont(self.empty_title_lbl.font())
        etf.setPointSizeF(max(11.5, etf.pointSizeF() + 1.5))
        etf.setWeight(QFont.Weight.DemiBold)
        self.empty_title_lbl.setFont(etf)
        self.empty_title_lbl.setAlignment(Qt.AlignCenter)
        ep_lay.addWidget(self.empty_title_lbl)

        self.empty_hint_lbl = QLabel(
            "自动聚合 QQ音乐 · 网易云 · 酷狗 · 酷我 · 咪咕 · 3 路并发直下 · 断点续传 · 写入歌曲封面标签",
            self.empty_panel,
        )
        self.empty_hint_lbl.setObjectName("musicDlEmptyHint")
        self.empty_hint_lbl.setAlignment(Qt.AlignCenter)
        self.empty_hint_lbl.setWordWrap(True)
        ep_lay.addWidget(self.empty_hint_lbl)

        self.recent_group = QWidget(self.empty_panel)
        self.recent_group.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Minimum)
        rg_lay = QVBoxLayout(self.recent_group)
        rg_lay.setContentsMargins(0, 6, 0, 4)
        rg_lay.setSpacing(8)
        self.recent_hdr = QLabel("最近搜索", self.recent_group)
        self.recent_hdr.setObjectName("musicDlChipHdr")
        self.recent_hdr.setAlignment(Qt.AlignCenter)
        rg_lay.addWidget(self.recent_hdr)
        self.recent_chips_row = QHBoxLayout()
        self.recent_chips_row.setContentsMargins(0, 2, 0, 2)
        self.recent_chips_row.setSpacing(8)
        self.recent_chips_row.setAlignment(Qt.AlignCenter)
        rg_lay.addLayout(self.recent_chips_row)
        self.recent_group.hide()
        ep_lay.addWidget(self.recent_group)

        self.seed_group = QWidget(self.empty_panel)
        self.seed_group.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Minimum)
        sg_lay = QVBoxLayout(self.seed_group)
        sg_lay.setContentsMargins(0, 6, 0, 4)
        sg_lay.setSpacing(8)
        self.seed_hdr = QLabel("热门试音快捷搜", self.seed_group)
        self.seed_hdr.setObjectName("musicDlChipHdr")
        self.seed_hdr.setAlignment(Qt.AlignCenter)
        sg_lay.addWidget(self.seed_hdr)
        seed_chips_row = QHBoxLayout()
        seed_chips_row.setContentsMargins(0, 2, 0, 2)
        seed_chips_row.setSpacing(8)
        seed_chips_row.setAlignment(Qt.AlignCenter)
        for q_text in _QUICK_SEED_QUERIES:
            chip = QPushButton(q_text, self.seed_group)
            chip.setObjectName("musicDlQuickChip")
            chip.setFixedHeight(32)
            chip.setCursor(Qt.PointingHandCursor)
            chip.clicked.connect(lambda _c=False, kw=q_text: self.search_keyword(kw))
            seed_chips_row.addWidget(chip)
        sg_lay.addLayout(seed_chips_row)
        ep_lay.addWidget(self.seed_group)

        self.results_lay.addWidget(self.empty_panel)
        self.results_lay.addStretch(1)
        self.results_scroll.setWidget(self.results_container)
        root.addWidget(self.results_scroll, 1)

        # Bottom Live Concurrent Queue Dock (shown whenever downloads exist)
        self.queue_dock = QFrame(self)
        self.queue_dock.setObjectName("musicDlQueueDock")
        qd_lay = QVBoxLayout(self.queue_dock)
        qd_lay.setContentsMargins(14, 12, 14, 12)
        qd_lay.setSpacing(8)

        qd_top = QHBoxLayout()
        qd_top.setContentsMargins(0, 0, 0, 0)
        qd_top.setSpacing(10)

        self.queue_title_lbl = QLabel("下载队列就绪", self.queue_dock)
        self.queue_title_lbl.setObjectName("musicDlQueueTitle")
        self.queue_title_lbl.setTextFormat(Qt.PlainText)
        qd_top.addWidget(self.queue_title_lbl, 1)

        self.queue_speed_lbl = QLabel("", self.queue_dock)
        self.queue_speed_lbl.setObjectName("musicDlQueueSpeed")
        self.queue_speed_lbl.setFont(mono_font(9.0, bold=True))
        qd_top.addWidget(self.queue_speed_lbl, 0)

        self.retry_failed_btn = QPushButton("重试失败", self.queue_dock)
        self.retry_failed_btn.setObjectName("musicDlQueueActionBtn")
        self.retry_failed_btn.setMinimumHeight(26)
        self.retry_failed_btn.setCursor(Qt.PointingHandCursor)
        self.retry_failed_btn.clicked.connect(self._retry_all_failed)
        self.retry_failed_btn.hide()
        qd_top.addWidget(self.retry_failed_btn, 0)

        self.cancel_all_btn = QPushButton("全部取消", self.queue_dock)
        self.cancel_all_btn.setObjectName("musicDlQueueCancelBtn")
        self.cancel_all_btn.setMinimumHeight(26)
        self.cancel_all_btn.setCursor(Qt.PointingHandCursor)
        self.cancel_all_btn.clicked.connect(self._cancel_all_downloads)
        qd_top.addWidget(self.cancel_all_btn, 0)

        self.clear_done_btn = QPushButton("收起", self.queue_dock)
        self.clear_done_btn.setObjectName("musicDlQueueActionBtn")
        self.clear_done_btn.setMinimumHeight(26)
        self.clear_done_btn.setCursor(Qt.PointingHandCursor)
        self.clear_done_btn.clicked.connect(self._dismiss_queue_dock)
        self.clear_done_btn.hide()
        qd_top.addWidget(self.clear_done_btn, 0)
        qd_lay.addLayout(qd_top)

        self.queue_progress = QProgressBar(self.queue_dock)
        self.queue_progress.setObjectName("musicDlQueueProgress")
        self.queue_progress.setFixedHeight(7)
        self.queue_progress.setTextVisible(False)
        self.queue_progress.setRange(0, 100)
        qd_lay.addWidget(self.queue_progress)

        self.queue_dock.hide()
        root.addWidget(self.queue_dock, 0)

        # Sync initial quality combo value without creating a file on pure reads
        self.set_selected_quality(self._quality, persist=False)

    def _refresh_empty_chips(self) -> None:
        while self.recent_chips_row.count():
            item = self.recent_chips_row.takeAt(0)
            w = item.widget() if item is not None else None
            if w is not None:
                w.deleteLater()
        try:
            recents = list(shared_search_history_store().list_recent("music", limit=6))
        except Exception:  # noqa: BLE001
            recents = []
        if not recents:
            self.recent_group.hide()
            return
        for kw in recents:
            btn = QPushButton(kw[:22], self.recent_group)
            btn.setObjectName("musicDlQuickChip")
            btn.setFixedHeight(32)
            btn.setCursor(Qt.PointingHandCursor)
            btn.setToolTip(f"搜索：{kw}")
            btn.clicked.connect(lambda _c=False, text=kw: self.search_keyword(text))
            self.recent_chips_row.addWidget(btn)
        self.recent_group.show()

    def _apply_theme(self) -> None:
        t = studio_theme.token
        bg = t("bg")
        surface = t("card")
        surface2 = t("card2")
        inp = t("input")
        border = t("border")
        border_strong = t("border_strong")
        track_bg = t("track")
        text = t("text")
        text2 = t("text")
        muted = t("muted")
        accent = t("accent")
        accent_hover = t("accent_hover")
        accent_text = t("accent_fg")
        accent_tint = t("accent_bg")
        ok = t("ok")
        warn = t("warn")
        danger = t("err")

        self.setStyleSheet(
            f"""
            QWidget#musicDownloaderPage {{
                background: {bg};
                color: {text};
            }}
            QFrame#musicDlSearchCard, QFrame#musicDlQueueDock, QFrame#musicDlEmptyPanel {{
                background: {surface};
                border: 1px solid {border};
                border-radius: 12px;
            }}
            QLabel#musicDlPageTitle, QLabel#musicDlEmptyTitle {{
                color: {text};
                background: transparent;
            }}
            QLabel#musicDlPageSub, QLabel#musicDlStatusLbl, QLabel#musicDlEmptyHint,
            QLabel#musicDlChipHdr, QLabel#musicDlRowSub, QLabel#musicDlRowIdx, QLabel#musicDlRowDur {{
                color: {muted};
                background: transparent;
            }}
            QLineEdit#musicDlSearchEdit {{
                background: {inp};
                color: {text};
                border: 1px solid {border_strong};
                border-radius: 9px;
                padding: 4px 12px;
                selection-background-color: {accent};
                selection-color: {accent_text};
            }}
            QLineEdit#musicDlSearchEdit:focus {{
                border: 1px solid {accent};
            }}
            QComboBox#musicDlQualityCombo, QComboBox#musicDlRowQuality {{
                background: {surface2};
                color: {text};
                border: 1px solid {border_strong};
                border-radius: 8px;
                padding: 3px 10px;
            }}
            QComboBox#musicDlQualityCombo:hover, QComboBox#musicDlRowQuality:hover {{
                border-color: {accent};
            }}
            QComboBox#musicDlQualityCombo QAbstractItemView,
            QComboBox#musicDlRowQuality QAbstractItemView {{
                background: {surface};
                color: {text};
                border: 1px solid {border_strong};
                selection-background-color: {accent_tint};
                selection-color: {accent};
            }}
            QPushButton#musicDlSearchBtn, QPushButton#musicDlBatchBtn {{
                background: {accent};
                color: {accent_text};
                border: none;
                border-radius: 8px;
                padding: 4px 14px;
                font-weight: 600;
            }}
            QPushButton#musicDlSearchBtn:hover, QPushButton#musicDlBatchBtn:hover {{
                background: {accent_hover};
            }}
            QPushButton#musicDlSourcesBtn, QPushButton#musicDlDirBtn, QPushButton#musicDlOpenDirBtn,
            QPushButton#musicDlUtilBtn, QPushButton#musicDlQuickChip, QPushButton#musicDlQueueActionBtn {{
                background: {surface2};
                color: {text2};
                border: 1px solid {border_strong};
                border-radius: 8px;
                padding: 4px 12px;
            }}
            QPushButton#musicDlSourcesBtn:hover, QPushButton#musicDlDirBtn:hover,
            QPushButton#musicDlOpenDirBtn:hover, QPushButton#musicDlUtilBtn:hover,
            QPushButton#musicDlQuickChip:hover, QPushButton#musicDlQueueActionBtn:hover {{
                border-color: {accent};
                color: {text};
            }}
            QPushButton#musicDlFilterPill {{
                background: {surface2};
                color: {text2};
                border: 1px solid {border_strong};
                border-radius: 13px;
                padding: 2px 10px;
            }}
            QPushButton#musicDlFilterPill:checked {{
                background: {accent_tint};
                color: {accent};
                border-color: {accent};
                font-weight: 600;
            }}
            QCheckBox#musicDlArtistDirChk {{
                color: {text2};
                spacing: 6px;
            }}
            QScrollArea#musicDlResultsScroll, QWidget#musicDlResultsContainer {{
                background: transparent;
                border: none;
            }}
            QFrame#musicDlTrackRow {{
                background: {surface};
                border: 1px solid {border};
                border-radius: 10px;
            }}
            QFrame#musicDlTrackRow:hover {{
                border-color: {accent};
                background: {surface2};
            }}
            QLabel#musicDlRowTitle {{
                color: {text};
                background: transparent;
            }}
            QLabel#musicDlRowStateLbl[tone="accent"] {{
                color: {accent};
                background: transparent;
            }}
            QLabel#musicDlRowStateLbl[tone="ok"] {{
                color: {ok};
                background: transparent;
            }}
            QLabel#musicDlRowStateLbl[tone="warn"] {{
                color: {warn};
                background: transparent;
            }}
            QLabel#musicDlRowStateLbl[tone="danger"] {{
                color: {danger};
                background: transparent;
            }}
            QLabel#musicDlRowStateLbl[tone="muted"] {{
                color: {muted};
                background: transparent;
            }}
            QPushButton#musicDlRowBtn {{
                background: {accent_tint};
                color: {accent};
                border: 1px solid {accent};
                border-radius: 8px;
                padding: 3px 12px;
                font-weight: 600;
            }}
            QPushButton#musicDlRowBtn:hover {{
                background: {accent};
                color: {accent_text};
            }}
            QPushButton#musicDlRowBtn[tone="done"] {{
                background: transparent;
                color: {ok};
                border: 1px solid {ok};
            }}
            QPushButton#musicDlRowBtn[tone="done"]:hover {{
                background: {ok};
                color: {accent_text};
            }}
            QPushButton#musicDlRowBtn[tone="cancel"], QPushButton#musicDlQueueCancelBtn {{
                background: transparent;
                color: {danger};
                border: 1px solid {danger};
                border-radius: 8px;
                padding: 3px 11px;
                font-weight: 600;
            }}
            QPushButton#musicDlRowBtn[tone="cancel"]:hover, QPushButton#musicDlQueueCancelBtn:hover {{
                background: {danger};
                color: {accent_text};
            }}
            QPushButton#musicDlRowBtn[tone="retry"] {{
                background: transparent;
                color: {warn};
                border: 1px solid {warn};
            }}
            QProgressBar#musicDlRowProgress, QProgressBar#musicDlQueueProgress {{
                background: {track_bg};
                border: 1px solid {border_strong};
                border-radius: 3px;
            }}
            QProgressBar#musicDlRowProgress::chunk, QProgressBar#musicDlQueueProgress::chunk {{
                background: {accent};
                border-radius: 3px;
            }}
            QLabel#musicDlQueueTitle {{
                color: {text};
                font-weight: 600;
                background: transparent;
            }}
            QLabel#musicDlQueueSpeed {{
                color: {accent};
                background: transparent;
            }}
            """
        )

    # ------------------------------------------------------------------ Actions & Search
    def _on_global_quality_changed(self, _index: int) -> None:
        q = MD.normalize_quality(str(self.quality_combo.currentData() or MD.DEFAULT_DOWNLOAD_QUALITY))
        self._quality = q
        self._save_pref("default_quality", q)
        for row in self._track_rows.values():
            if shiboken6.isValid(row):
                row.set_quality(q, is_global_sync=True)

    def _choose_download_dir(self) -> None:
        picked = QFileDialog.getExistingDirectory(
            self,
            "选择音乐下载保存目录",
            str(self._download_dir),
        )
        if picked:
            self.set_download_dir(picked)
            self._toast(f"音乐下载目录已设为：{picked}")

    def _cancel_search(self) -> None:
        ev = self._search_stop
        if ev is not None:
            ev.set()
            self._search_stop = None

    def _on_search_clicked(self) -> None:
        kw = self.search_input.text().strip()
        if not kw:
            self.search_input.setFocus()
            return
        if should_record_query(kw) and not MD.is_playlist_or_album_query(kw):
            try:
                shared_search_history_store().record("music", kw)
            except Exception:  # noqa: BLE001
                pass
        self._start_search(kw)

    def _start_search(self, kw: str | None = None) -> None:
        text = (kw if kw is not None else self.search_input.text()).strip()
        if not text:
            self.search_input.setFocus()
            return
        self._cancel_search()
        self._search_gen += 1
        gen = self._search_gen
        stop_ev = threading.Event()
        self._search_stop = stop_ev
        self._last_query = text
        self._platform_filter = "all"

        self.search_btn.setEnabled(False)
        is_pl = MD.is_playlist_or_album_query(text)
        self.status_lbl.setText("正在解析歌单 / 专辑曲目…" if is_pl else f"正在聚合搜索「{text}」…")
        proxy = self._proxy_for_sites()

        def _on_first_wave(tracks_tuple: tuple[FreeMusicTrack, ...]) -> None:
            if stop_ev.is_set() or self._closed:
                return
            try:
                if shiboken6.isValid(self):
                    self._sig_search_first_wave.emit(gen, tracks_tuple)
            except RuntimeError:
                pass

        def _worker() -> None:
            try:
                res = MD.search_music(
                    text,
                    limit=50 if is_pl else 36,
                    proxy=proxy,
                    stop=stop_ev,
                    on_first_wave=_on_first_wave,
                )
                err = ""
            except InterruptedError:
                return
            except Exception as exc:  # noqa: BLE001
                res = None
                err = str(exc) or "搜索失败，请检查网络或代理设置"
            if stop_ev.is_set() or self._closed:
                return
            try:
                if shiboken6.isValid(self):
                    self._sig_search_done.emit(gen, res, err)
            except RuntimeError:
                pass

        threading.Thread(target=_worker, name=f"cozone-music-search-{gen}", daemon=True).start()

    def _on_search_first_wave(self, gen: int, tracks_obj: object) -> None:
        if self._closed or gen != self._search_gen or not shiboken6.isValid(self):
            return
        tracks = list(tracks_obj) if isinstance(tracks_obj, (list, tuple)) else []
        if not tracks:
            return
        self._all_tracks = tracks
        self._recompute_source_counts()
        self._rebuild_visible_rows()
        self.status_lbl.setText(f"已展示首批 {len(tracks)} 首，正在合并更多平台…")

    def _on_search_done(self, gen: int, res_obj: object, err: str) -> None:
        if self._closed or gen != self._search_gen or not shiboken6.isValid(self):
            return
        self.search_btn.setEnabled(True)
        if err:
            self.status_lbl.setText(f"搜索失败：{err}")
            self._toast(f"音乐搜索失败：{err}")
            return
        res = res_obj if isinstance(res_obj, MD.MusicSearchResult) else None
        tracks = list(res.tracks) if res is not None else []
        self._all_tracks = tracks
        self._recompute_source_counts()
        self._rebuild_visible_rows()
        self._refresh_empty_chips()

        if not tracks:
            self.status_lbl.setText(f"未找到与「{self._last_query}」匹配的歌曲，可换个关键词重试")
        elif res is not None and res.is_playlist:
            self.status_lbl.setText(f"已解析歌单/专辑共 {len(tracks)} 首 · 勾选可批量下载")
        else:
            src_n = len(self._source_counts)
            src_txt = f"（覆盖 {src_n} 个平台）" if src_n > 1 else ""
            self.status_lbl.setText(f"找到 {len(tracks)} 首{src_txt} · 双击行或点下载即可加入并发队列")

    def _recompute_source_counts(self) -> None:
        counts: dict[str, int] = {}
        for tr in self._all_tracks:
            s = str(tr.source or "").lower()
            if s:
                counts[s] = counts.get(s, 0) + 1
        self._source_counts = counts
        self._refresh_filter_pills()

    def _refresh_filter_pills(self) -> None:
        total = len(self._all_tracks)
        if total == 0:
            self.filter_bar.hide()
            return
        visible_extra = 0
        for p_key, p_label in MD.AGGREGATE_PLATFORM_FILTERS:
            btn = self._filter_btns.get(p_key)
            if btn is None:
                continue
            if p_key == "all":
                btn.setText(f"全部 {total}")
                btn.show()
            else:
                cnt = self._source_counts.get(p_key, 0)
                if cnt > 0:
                    btn.setText(f"{p_label} {cnt}")
                    btn.show()
                    visible_extra += 1
                else:
                    btn.hide()
        self.filter_bar.setVisible(visible_extra >= 2)
        self._update_filter_pills_checked()

    def _update_filter_pills_checked(self) -> None:
        for p_key, btn in self._filter_btns.items():
            btn.setChecked(p_key == self._platform_filter)

    def _clear_track_rows(self) -> None:
        for row in self._track_rows.values():
            if shiboken6.isValid(row):
                row.setParent(None)
                row.deleteLater()
        self._track_rows.clear()

    def _rebuild_visible_rows(self) -> None:
        self._clear_track_rows()
        if self._platform_filter == "all":
            shown = list(self._all_tracks)
        else:
            shown = [
                tr for tr in self._all_tracks
                if str(tr.source or "").lower() == self._platform_filter
            ]

        has_rows = bool(shown)
        self.empty_panel.setVisible(not has_rows)
        self.select_all_btn.setVisible(has_rows)
        self.batch_dl_btn.setVisible(has_rows)
        if not has_rows:
            self._update_batch_button()
            return

        # Insert track rows right before the trailing stretch
        insert_pos = max(0, self.results_lay.count() - 1)
        for idx, track in enumerate(shown):
            row = _AggregateTrackRow(
                idx,
                track,
                default_quality=self._quality,
                parent=self.results_container,
            )
            row.download_requested.connect(self._on_row_download_requested)
            row.cancel_requested.connect(self._on_row_cancel_requested)
            row.reveal_requested.connect(lambda p: _reveal_file_in_explorer(Path(p)))
            row.selection_changed.connect(self._update_batch_button)
            existing_snap = self._track_snapshots.get(track.track_id)
            if existing_snap is not None:
                row.apply_snapshot(existing_snap)
            self.results_lay.insertWidget(insert_pos + idx, row)
            self._track_rows[track.track_id] = row

        self._update_batch_button()

    def _update_batch_button(self) -> None:
        rows = [r for r in self._track_rows.values() if shiboken6.isValid(r)]
        checked = sum(1 for r in rows if r.check.isChecked())
        if checked > 0:
            self.batch_dl_btn.setText(f"批量下载 ({checked})")
            self.batch_dl_btn.setEnabled(True)
        else:
            self.batch_dl_btn.setText("全部下载")
            self.batch_dl_btn.setEnabled(bool(rows))
        self.select_all_btn.setText("取消全选" if (rows and checked == len(rows)) else "全选")

    def _toggle_select_all(self) -> None:
        rows = [r for r in self._track_rows.values() if shiboken6.isValid(r)]
        if not rows:
            return
        all_checked = all(r.check.isChecked() for r in rows)
        for r in rows:
            r.check.blockSignals(True)
            r.check.setChecked(not all_checked)
            r.check.blockSignals(False)
        self._update_batch_button()

    # ------------------------------------------------------------------ Concurrent Downloads
    def _enqueue_track(self, track: FreeMusicTrack, quality: str) -> str | None:
        try:
            return self._queue.enqueue(
                track,
                dest_dir=self._download_dir,
                quality=quality,
                skip_existing=True,
                organize_by_artist=self._organize_by_artist,
                embed_metadata=True,
                fetch_cover=True,
            )
        except Exception as exc:  # noqa: BLE001
            self._toast(f"加入下载队列失败：{exc}")
            return None

    def _on_row_download_requested(self, track_id: str, quality: str) -> None:
        row = self._track_rows.get(track_id)
        if row is None or not shiboken6.isValid(row):
            return
        self._enqueue_track(row.track, quality)

    def _on_row_cancel_requested(self, task_id: str) -> None:
        self._queue.cancel_task(task_id)

    def _download_selected_tracks(self) -> None:
        rows = [r for r in self._track_rows.values() if shiboken6.isValid(r)]
        picked = [r for r in rows if r.check.isChecked()]
        if not picked:
            picked = rows
        if not picked:
            return
        count = 0
        for row in picked:
            if self._enqueue_track(row.track, row.selected_quality()):
                count += 1
        if count > 0:
            self._toast(f"已将 {count} 首加入并发下载队列（最多 {self._queue.max_workers} 路并发）")

    def _retry_all_failed(self) -> None:
        requeued = self._queue.retry_failed()
        if requeued:
            self._toast(f"已重新加入 {len(requeued)} 首失败任务")

    def _cancel_all_downloads(self) -> None:
        n = self._queue.cancel_all()
        if n > 0:
            self._toast(f"已取消 {n} 个下载任务")

    def _dismiss_queue_dock(self) -> None:
        self._queue.clear_finished()
        if self._queue.summary().total == 0:
            self.queue_dock.hide()

    def _emit_task_update_threadsafe(self, snap: MD.DownloadTaskSnapshot) -> None:
        if self._closed:
            return
        try:
            if shiboken6.isValid(self):
                self._sig_task_update.emit(snap)
        except RuntimeError:
            pass

    def _emit_summary_update_threadsafe(self, summary: MD.QueueSummary) -> None:
        if self._closed:
            return
        try:
            if shiboken6.isValid(self):
                self._sig_summary_update.emit(summary)
        except RuntimeError:
            pass

    def _on_task_update(self, snap_obj: object) -> None:
        if self._closed or not shiboken6.isValid(self):
            return
        if not isinstance(snap_obj, MD.DownloadTaskSnapshot):
            return
        prev = self._track_snapshots.get(snap_obj.track.track_id)
        if (
            prev is not None
            and prev.task_id == snap_obj.task_id
            and prev.state in ("done", "skipped", "failed", "cancelled")
            and snap_obj.state not in ("done", "skipped", "failed", "cancelled")
        ):
            return
        self._track_snapshots[snap_obj.track.track_id] = snap_obj
        row = self._track_rows.get(snap_obj.track.track_id)
        if row is not None and shiboken6.isValid(row):
            row.apply_snapshot(snap_obj)

    def _on_summary_update(self, summary_obj: object) -> None:
        del summary_obj
        if self._closed or not shiboken6.isValid(self):
            return
        s = self._queue.summary()
        if s.total == 0:
            self.queue_dock.hide()
            return
        self.queue_dock.show()

        parts: list[str] = []
        if s.active > 0:
            parts.append(f"下载中 {s.active}")
        if s.queued > 0:
            parts.append(f"排队 {s.queued}")
        if s.done > 0:
            parts.append(f"已完成 {s.done}")
        if s.skipped > 0:
            parts.append(f"已跳过 {s.skipped}")
        if s.failed > 0:
            parts.append(f"失败 {s.failed}")
        if s.cancelled > 0 and s.active == 0 and s.queued == 0:
            parts.append(f"已取消 {s.cancelled}")
        self.queue_title_lbl.setText(" · ".join(parts) or "下载队列")

        if s.active > 0 and s.total_speed_bps > 0:
            self.queue_speed_lbl.setText(MD.format_speed(s.total_speed_bps))
            self.queue_speed_lbl.show()
        else:
            self.queue_speed_lbl.hide()

        running = s.active + s.queued
        self.cancel_all_btn.setVisible(running > 0)
        self.retry_failed_btn.setVisible(s.failed > 0)
        if s.failed > 0:
            self.retry_failed_btn.setText(f"重试失败 ({s.failed})")
        self.clear_done_btn.setVisible(running == 0)

        if running == 0:
            self.queue_progress.setRange(0, 100)
            self.queue_progress.setValue(100)
        elif s.total_bytes_known > 0:
            self.queue_progress.setRange(0, 100)
            pct = max(1, min(99, int(s.total_bytes_done * 100 / s.total_bytes_known)))
            self.queue_progress.setValue(pct)
        else:
            self.queue_progress.setRange(0, 0)

    def shutdown(self) -> None:
        self._closed = True
        self._cancel_search()
        self._queue.shutdown()
        unbind = getattr(self, "_unbind_theme", None)
        if callable(unbind):
            try:
                unbind()
            except Exception:  # noqa: BLE001
                pass
            self._unbind_theme = None


__all__ = ["MusicHubPage"]
