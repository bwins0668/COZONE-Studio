"""Pure Multi-Platform Aggregate Music Downloader Page for Studio.

Provides a focused, zero-clutter aggregate music downloader without any playback engine:
- Single search bar supporting song/artist/album queries AND direct NetEase / QQ Music
  playlist & album URLs, with fast first-wave streaming results.
- Platform filter pills (全部 / QQ音乐 / 网易云 / 酷狗 / 酷我 / 咪咕) and compact batch
  selection toolbar (全选本页 / 仅选无损 / 反选 / 批量下载所选).
- 5 selectable audio quality tiers (128k / 320k / 无损 FLAC / Hi-Res 母带 / 臻品母带),
  persistent filename & folder naming templates, and `.lrc` lyrics preferences.
- True concurrent multi-track download queue (3 parallel workers) with collapsible
  Download Queue & History panel persisted atomically across restarts (up to 200 items).
"""
from __future__ import annotations

import inspect
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import uuid

import shiboken6
from PySide6.QtCore import Qt, QTimer, QUrl, Signal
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
_HISTORY_FILENAME = "music_download_history.json"
_HISTORY_MAX_ITEMS = 200
_HISTORY_VISIBLE_LIMIT = 50

MUSIC_NAMING_TEMPLATES: tuple[tuple[str, str], ...] = (
    ("artist_title", "歌手 - 歌名"),
    ("title_artist", "歌名 - 歌手"),
    ("album_numbered", "歌手/专辑/01 - 歌名"),
)
DEFAULT_NAMING_TEMPLATE: str = "artist_title"
_VALID_NAMING_TEMPLATES: frozenset[str] = frozenset(k for k, _lbl in MUSIC_NAMING_TEMPLATES)

_LOSSLESS_HINT_TOKENS: tuple[str, ...] = (
    "FLAC",
    "HI-RES",
    "HIRES",
    "DSD",
    "DSF",
    "DFF",
    "WAV",
    "APE",
    "ALAC",
    "LOSSLESS",
    "SQ",
    "MASTER",
    "母带",
    "无损",
)

_QUICK_SEED_QUERIES: tuple[str, ...] = (
    "周杰伦 晴天",
    "陈奕迅 十年",
    "蔡琴 渡口",
    "林俊杰 江南",
    "Beyond 海阔天空",
    "王菲 红豆",
)


def normalize_naming_template(raw: str | None) -> str:
    val = str(raw or "").strip().lower()
    return val if val in _VALID_NAMING_TEMPLATES else DEFAULT_NAMING_TEMPLATE


def _track_is_lossless(track: FreeMusicTrack) -> bool:
    if bool(getattr(track, "lossless", False)):
        return True
    hint = str(getattr(track, "quality_hint", "") or "").strip().upper()
    if not hint:
        return False
    return any(tok in hint for tok in _LOSSLESS_HINT_TOKENS)


def _quality_badge_label(track: FreeMusicTrack) -> tuple[str, bool]:
    raw = str(getattr(track, "quality_hint", "") or "").strip()
    if not raw:
        return "", False
    up = raw.upper()
    if any(k in up for k in ("DSD", "DSF", "DFF", "MASTER", "母带")):
        return "母带", True
    if "HI-RES" in up or "HIRES" in up or "24BIT" in up or "96KHZ" in up:
        return "Hi-Res", True
    if any(k in up for k in ("FLAC", "WAV", "APE", "ALAC", "LOSSLESS", "SQ", "无损")):
        return "无损", True
    if "320" in up or "EXHIGH" in up or "HQ" in up:
        return "320k", False
    if "128" in up or "STANDARD" in up or "MP3" in up:
        return "128k", False
    return raw[:8], _track_is_lossless(track)


def format_naming_template_preview(
    track: FreeMusicTrack,
    template: str = DEFAULT_NAMING_TEMPLATE,
    *,
    track_number: int = 1,
    ext: str = "flac",
) -> str:
    """Format a relative path preview for the chosen naming template (delegates to core if present)."""
    tpl = normalize_naming_template(template)
    core_renderer = getattr(MD, "render_music_output_path", None)
    if callable(core_renderer):
        try:
            rendered = core_renderer(Path("."), track, ext, naming_template=tpl, track_number=track_number)
            return Path(rendered).as_posix().lstrip("./")
        except Exception:  # noqa: BLE001
            pass
    artist = MD.sanitize_filename(track.artist, fallback="未知歌手", max_len=48)
    title = MD.sanitize_filename(track.title, fallback="track", max_len=72)
    album = MD.sanitize_filename(track.album, fallback="未知专辑", max_len=48)
    clean_ext = str(ext or "flac").lstrip(".") or "flac"
    if tpl == "title_artist":
        return f"{title} - {artist}.{clean_ext}"
    if tpl == "album_numbered":
        num = max(1, int(track_number or 1))
        return f"{artist}/{album}/{num:02d} - {title}.{clean_ext}"
    return f"{artist} - {title}.{clean_ext}"


def _atomic_write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _compact_path_label(path: Path, max_chars: int = 20) -> str:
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


def _snapshot_state_to_history(state: str) -> str:
    st = str(state or "").strip().lower()
    if st in ("done", "skipped", "completed"):
        return "completed"
    if st in ("failed", "cancelled"):
        return "failed"
    return "pending"


class MusicDownloadHistoryStore:
    """Atomic JSON persistence for up to 200 recent music download records."""

    def __init__(self, path_getter, *, max_items: int = _HISTORY_MAX_ITEMS) -> None:
        self._path_getter = path_getter
        self._max_items = max(1, int(max_items))
        self._records: list[dict[str, object]] = []
        self.load()

    @property
    def path(self) -> Path:
        return Path(self._path_getter())

    @staticmethod
    def _sanitize_record(raw: object) -> dict[str, object] | None:
        if not isinstance(raw, dict):
            return None
        title = str(raw.get("title", "") or "").strip()
        track_id = str(raw.get("track_id", "") or "").strip()
        if not title and not track_id:
            return None
        rec_id = str(raw.get("record_id", "") or track_id or uuid.uuid4().hex[:12]).strip()
        state = _snapshot_state_to_history(str(raw.get("state", "pending") or "pending"))
        try:
            dur = max(0, int(raw.get("duration_s", 0) or 0))
        except (TypeError, ValueError):
            dur = 0
        try:
            total_b = max(0, int(raw.get("total_bytes", 0) or 0))
        except (TypeError, ValueError):
            total_b = 0
        try:
            updated = float(raw.get("updated_at", 0.0) or 0.0)
        except (TypeError, ValueError):
            updated = 0.0
        return {
            "record_id": rec_id,
            "track_id": track_id or rec_id,
            "source": str(raw.get("source", "") or "").strip(),
            "rid": str(raw.get("rid", "") or "").strip(),
            "title": title or "未知歌曲",
            "artist": str(raw.get("artist", "") or "").strip(),
            "album": str(raw.get("album", "") or "").strip(),
            "duration_s": dur,
            "cover_url": str(raw.get("cover_url", "") or "").strip(),
            "source_label": str(raw.get("source_label", "") or "").strip(),
            "quality_hint": str(raw.get("quality_hint", "") or "").strip(),
            "requested_quality": MD.normalize_quality(str(raw.get("requested_quality", "") or "")),
            "actual_quality": str(raw.get("actual_quality", "") or "").strip(),
            "quality_label": str(raw.get("quality_label", "") or "").strip(),
            "naming_template": normalize_naming_template(str(raw.get("naming_template", "") or "")),
            "save_lrc_sidecar": bool(raw.get("save_lrc_sidecar", False)),
            "embed_lyrics": bool(raw.get("embed_lyrics", True)),
            "organize_by_artist": bool(raw.get("organize_by_artist", False)),
            "dest_dir": str(raw.get("dest_dir", "") or "").strip(),
            "saved_path": str(raw.get("saved_path", "") or "").strip(),
            "state": state,
            "stage_text": str(raw.get("stage_text", "") or "").strip(),
            "error": str(raw.get("error", "") or "").strip(),
            "total_bytes": total_b,
            "updated_at": updated,
        }

    def load(self) -> list[dict[str, object]]:
        loaded: list[dict[str, object]] = []
        try:
            p = self.path
            if p.is_file():
                raw_data = json.loads(p.read_text(encoding="utf-8"))
                raw_items = raw_data.get("items", []) if isinstance(raw_data, dict) else raw_data
                if isinstance(raw_items, list):
                    seen: set[str] = set()
                    for item in raw_items:
                        clean = self._sanitize_record(item)
                        if clean is None:
                            continue
                        rid = str(clean["record_id"])
                        if rid in seen:
                            continue
                        seen.add(rid)
                        loaded.append(clean)
                        if len(loaded) >= self._max_items:
                            break
        except Exception:  # noqa: BLE001
            loaded = []
        self._records = loaded
        return self.records()

    def save(self) -> None:
        self._save()

    def _save(self) -> None:
        try:
            payload = {
                "version": 1,
                "max_items": self._max_items,
                "items": self._records[: self._max_items],
            }
            _atomic_write_json(self.path, payload)
        except Exception:  # noqa: BLE001
            pass

    def records(self) -> list[dict[str, object]]:
        return [dict(r) for r in self._records]

    def get(self, record_id: str) -> dict[str, object] | None:
        for r in self._records:
            if r.get("record_id") == record_id:
                return dict(r)
        return None

    def upsert(self, record: dict[str, object], *, persist: bool = True) -> dict[str, object] | None:
        clean = self._sanitize_record(record)
        if clean is None:
            return None
        if not clean.get("updated_at"):
            clean["updated_at"] = time.time()
        rec_id = str(clean["record_id"])
        self._records = [r for r in self._records if r.get("record_id") != rec_id]
        self._records.insert(0, clean)
        if len(self._records) > self._max_items:
            self._records = self._records[: self._max_items]
        if persist:
            self.save()
        return dict(clean)

    def remove(self, record_id: str, *, persist: bool = True) -> bool:
        before = len(self._records)
        self._records = [r for r in self._records if r.get("record_id") != record_id]
        changed = len(self._records) != before
        if changed and persist:
            self.save()
        return changed

    def clear_completed(self, *, persist: bool = True) -> int:
        before = len(self._records)
        self._records = [r for r in self._records if r.get("state") != "completed"]
        removed = before - len(self._records)
        if removed > 0 and persist:
            self.save()
        return removed

    def counts(self) -> dict[str, int]:
        pending = completed = failed = 0
        for r in self._records:
            st = r.get("state")
            if st == "completed":
                completed += 1
            elif st == "failed":
                failed += 1
            else:
                pending += 1
        return {
            "pending": pending,
            "completed": completed,
            "failed": failed,
            "total": len(self._records),
        }

    def latest_completed_path(self) -> Path | None:
        for r in self._records:
            if r.get("state") == "completed":
                sp = str(r.get("saved_path", "") or "").strip()
                if sp:
                    return Path(sp)
        return None


def _track_from_history_record(rec: dict[str, object]) -> FreeMusicTrack:
    return FreeMusicTrack(
        track_id=str(rec.get("track_id") or rec.get("record_id") or ""),
        source=str(rec.get("source") or "qq"),
        rid=str(rec.get("rid") or ""),
        title=str(rec.get("title") or "未知歌曲"),
        artist=str(rec.get("artist") or ""),
        album=str(rec.get("album") or ""),
        duration_s=int(rec.get("duration_s") or 0),
        cover_url=str(rec.get("cover_url") or ""),
        source_label=str(rec.get("source_label") or "聚合"),
        quality_hint=str(rec.get("quality_hint") or "FLAC"),
    )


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
        self._state: str = "idle"
        self._saved_path: str = ""
        self._user_overrode_quality: bool = False

        self.setObjectName("musicDlTrackRow")
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.setMinimumHeight(56)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(10, 8, 10, 8)
        lay.setSpacing(8)

        self.check = QCheckBox(self)
        self.check.setObjectName("musicDlRowCheck")
        self.check.setToolTip("勾选用于批量下载")
        self.check.stateChanged.connect(lambda _s: self.selection_changed.emit())
        lay.addWidget(self.check, 0, Qt.AlignVCenter)

        self.idx_lbl = QLabel(f"{index + 1:02d}", self)
        self.idx_lbl.setObjectName("musicDlRowIdx")
        self.idx_lbl.setFont(mono_font(9.0))
        self.idx_lbl.setMinimumWidth(24)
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
        self.title_lbl.setMinimumWidth(0)
        self.title_lbl.setToolTip(f"{track.artist} - {track.title}" if track.artist else track.title)
        info_col.addWidget(self.title_lbl)

        sub_parts = [p for p in (track.artist, track.album, track.source_label or track.source) if p]
        self.sub_lbl = QLabel(" · ".join(sub_parts) or "聚合源", self)
        self.sub_lbl.setObjectName("musicDlRowSub")
        self.sub_lbl.setTextFormat(Qt.PlainText)
        self.sub_lbl.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.sub_lbl.setMinimumWidth(0)
        info_col.addWidget(self.sub_lbl)
        lay.addLayout(info_col, 1)

        badge_text, is_lossless = _quality_badge_label(track)
        self.quality_badge_lbl = QLabel(badge_text, self)
        self.quality_badge_lbl.setObjectName("musicDlQualityBadge")
        self.quality_badge_lbl.setTextFormat(Qt.PlainText)
        self.quality_badge_lbl.setProperty("lossless", "true" if is_lossless else "false")
        self.quality_badge_lbl.setAlignment(Qt.AlignCenter)
        if not badge_text:
            self.quality_badge_lbl.hide()
        lay.addWidget(self.quality_badge_lbl, 0, Qt.AlignVCenter)

        # Inline live progress & state feedback column (only shown once interacted with)
        self.state_box = QWidget(self)
        self.state_box.setObjectName("musicDlRowStateBox")
        self.state_box.setMinimumWidth(132)
        self.state_box.setMaximumWidth(220)
        self.state_box.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        st_lay = QVBoxLayout(self.state_box)
        st_lay.setContentsMargins(4, 2, 4, 2)
        st_lay.setSpacing(5)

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
        self.dur_lbl.setMinimumWidth(42)
        self.dur_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        lay.addWidget(self.dur_lbl, 0, Qt.AlignVCenter)

        self.quality_combo = QComboBox(self)
        self.quality_combo.setObjectName("musicDlRowQuality")
        self.quality_combo.setMinimumWidth(108)
        self.quality_combo.setMinimumHeight(30)
        self.quality_combo.setCursor(Qt.PointingHandCursor)
        for q_key, q_label, _short in MD.MUSIC_QUALITY_TIERS:
            self.quality_combo.addItem(q_label, q_key)
        self.set_quality(default_quality, is_global_sync=True)
        self.quality_combo.activated.connect(self._on_quality_activated)
        lay.addWidget(self.quality_combo, 0, Qt.AlignVCenter)

        self.dl_btn = QPushButton("下载", self)
        self.dl_btn.setObjectName("musicDlRowBtn")
        self.dl_btn.setMinimumWidth(74)
        self.dl_btn.setMinimumHeight(30)
        self.dl_btn.setCursor(Qt.PointingHandCursor)
        self.dl_btn.clicked.connect(self._on_action_clicked)
        lay.addWidget(self.dl_btn, 0, Qt.AlignVCenter)
        self._applied_state_tone: str | None = None
        self._applied_btn_tone: str | None = None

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
            state_tone = "muted"
            btn_tone = "cancel"
            self.state_lbl.setText("排队中…")
            if self.row_progress.maximum() != 0:
                self.row_progress.setRange(0, 0)
            self.row_progress.show()
            if self.dl_btn.text() != "取消":
                self.dl_btn.setText("取消")
            if self.quality_combo.isEnabled():
                self.quality_combo.setEnabled(False)
        elif snap.state in ("resolving", "tagging"):
            state_tone = "accent"
            btn_tone = "cancel"
            self.state_lbl.setText(snap.stage_text or "解析中…")
            if self.row_progress.maximum() != 0:
                self.row_progress.setRange(0, 0)
            self.row_progress.show()
            if self.dl_btn.text() != "取消":
                self.dl_btn.setText("取消")
            if self.quality_combo.isEnabled():
                self.quality_combo.setEnabled(False)
        elif snap.state == "downloading":
            state_tone = "accent"
            btn_tone = "cancel"
            self.state_lbl.setText(snap.stage_text or "下载中…")
            if snap.total_bytes > 0:
                if self.row_progress.maximum() != 100:
                    self.row_progress.setRange(0, 100)
                if self.row_progress.value() != snap.progress_pct:
                    self.row_progress.setValue(snap.progress_pct)
            else:
                if self.row_progress.maximum() != 0:
                    self.row_progress.setRange(0, 0)
            self.row_progress.show()
            if self.dl_btn.text() != "取消":
                self.dl_btn.setText("取消")
            if self.quality_combo.isEnabled():
                self.quality_combo.setEnabled(False)
        elif snap.state in ("done", "skipped"):
            is_down = bool(snap.result is not None and snap.result.downgraded)
            state_tone = "warn" if is_down else "ok"
            btn_tone = "done"
            self.state_lbl.setText(snap.stage_text or "已完成")
            self.state_lbl.setToolTip(self._saved_path or snap.stage_text)
            if self.row_progress.maximum() != 100:
                self.row_progress.setRange(0, 100)
            self.row_progress.setValue(100)
            self.row_progress.hide()
            if self.dl_btn.text() != "定位文件":
                self.dl_btn.setText("定位文件")
            if not self.quality_combo.isEnabled():
                self.quality_combo.setEnabled(True)
        elif snap.state == "failed":
            state_tone = "danger"
            btn_tone = "retry"
            err_txt = snap.stage_text or "下载失败"
            self.state_lbl.setText(err_txt[:24] + ("…" if len(err_txt) > 24 else ""))
            self.state_lbl.setToolTip(err_txt)
            self.row_progress.hide()
            if self.dl_btn.text() != "重试":
                self.dl_btn.setText("重试")
            if not self.quality_combo.isEnabled():
                self.quality_combo.setEnabled(True)
        else:  # cancelled
            state_tone = "muted"
            btn_tone = "idle"
            self.state_lbl.setText("已取消")
            self.row_progress.hide()
            if self.dl_btn.text() != "重试":
                self.dl_btn.setText("重试")
            if not self.quality_combo.isEnabled():
                self.quality_combo.setEnabled(True)

        if state_tone != self._applied_state_tone:
            self.state_lbl.setProperty("tone", state_tone)
            self.state_lbl.style().unpolish(self.state_lbl)
            self.state_lbl.style().polish(self.state_lbl)
            self._applied_state_tone = state_tone
        if btn_tone != self._applied_btn_tone:
            self.dl_btn.setProperty("tone", btn_tone)
            self.dl_btn.style().unpolish(self.dl_btn)
            self.dl_btn.style().polish(self.dl_btn)
            self._applied_btn_tone = btn_tone


class _HistoryRecordRow(QFrame):
    """Single compact row inside the collapsible Download Queue & History panel."""

    retry_requested = Signal(str)   # record_id
    locate_requested = Signal(str)  # saved_path

    def __init__(self, record: dict[str, object], *, is_active: bool = False, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.record_id = str(record.get("record_id") or "")
        self.saved_path = str(record.get("saved_path") or "")
        self.state = str(record.get("state") or "pending")

        self.setObjectName("musicDlHistoryRow")
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.setMinimumHeight(38)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(10, 5, 10, 5)
        lay.setSpacing(8)

        badge_text = "已完成" if self.state == "completed" else "失败" if self.state == "failed" else ("下载中" if is_active else "待完成")
        badge_tone = "ok" if self.state == "completed" else "danger" if self.state == "failed" else "accent"
        self.badge_lbl = QLabel(badge_text, self)
        self.badge_lbl.setObjectName("musicDlHistoryBadge")
        self.badge_lbl.setTextFormat(Qt.PlainText)
        self.badge_lbl.setProperty("tone", badge_tone)
        self.badge_lbl.setAlignment(Qt.AlignCenter)
        lay.addWidget(self.badge_lbl, 0, Qt.AlignVCenter)

        artist = str(record.get("artist") or "").strip()
        title = str(record.get("title") or "未知歌曲").strip()
        q_lbl = str(record.get("quality_label") or MD.quality_short_badge(str(record.get("requested_quality") or ""))).strip()
        name_txt = f"{artist} - {title}" if artist else title
        if q_lbl:
            name_txt = f"{name_txt} · {q_lbl}"

        self.title_lbl = QLabel(name_txt, self)
        self.title_lbl.setObjectName("musicDlHistoryTitle")
        self.title_lbl.setTextFormat(Qt.PlainText)
        self.title_lbl.setMinimumWidth(0)
        self.title_lbl.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        lay.addWidget(self.title_lbl, 1, Qt.AlignVCenter)

        detail_txt = str(record.get("stage_text") or record.get("error") or "").strip()
        if not detail_txt:
            total_b = int(record.get("total_bytes") or 0)
            detail_txt = MD.format_bytes(total_b) if total_b > 0 else badge_text
        self.detail_lbl = QLabel(detail_txt[:28] + ("…" if len(detail_txt) > 28 else ""), self)
        self.detail_lbl.setObjectName("musicDlHistoryDetail")
        self.detail_lbl.setTextFormat(Qt.PlainText)
        self.detail_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        lay.addWidget(self.detail_lbl, 0, Qt.AlignVCenter)

        self.action_btn = QPushButton(self)
        self.action_btn.setObjectName("musicDlHistoryRowBtn")
        self.action_btn.setMinimumHeight(26)
        self.action_btn.setCursor(Qt.PointingHandCursor)
        if self.state == "completed" and self.saved_path:
            self.action_btn.setText("定位文件")
            self.action_btn.setProperty("tone", "done")
            self.action_btn.setToolTip("在文件夹中定位此音频")
            self.action_btn.clicked.connect(lambda: self.locate_requested.emit(self.saved_path))
        elif self.state in ("failed", "pending") and not is_active:
            self.action_btn.setText("重试")
            self.action_btn.setProperty("tone", "retry")
            self.action_btn.setToolTip("重新下载此曲目")
            self.action_btn.clicked.connect(lambda: self.retry_requested.emit(self.record_id))
        else:
            self.action_btn.hide()
        lay.addWidget(self.action_btn, 0, Qt.AlignVCenter)


class MusicHubPage(QWidget):
    """Pure Multi-Platform Aggregate Music Downloader Page."""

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
        self._naming_template: str = normalize_naming_template(
            str(self._prefs_data.get("naming_template", DEFAULT_NAMING_TEMPLATE) or "")
        )
        self._save_lrc_sidecar: bool = bool(self._prefs_data.get("save_lrc_sidecar", False))
        self._embed_lyrics: bool = bool(self._prefs_data.get("embed_lyrics", True))

        saved_dir = str(self._prefs_data.get("download_dir", "") or "").strip()
        if saved_dir and Path(saved_dir).parent.exists():
            self._download_dir: Path = Path(saved_dir)
        else:
            self._download_dir = MD.default_music_download_dir(getattr(host_obj, "s", None))

        # Persistent history store (up to 200 items, atomic write, coalesced 250ms saves)
        self._history_store = MusicDownloadHistoryStore(self._history_path, max_items=_HISTORY_MAX_ITEMS)
        self._history_expanded: bool = False
        self._history_rows: list[_HistoryRecordRow] = []
        self._history_rows_dirty: bool = False
        self._batch_enqueuing: bool = False
        self._history_save_dirty: bool = False
        self._history_save_timer = QTimer(self)
        self._history_save_timer.setSingleShot(True)
        self._history_save_timer.setInterval(250)
        self._history_save_timer.timeout.connect(self._flush_history_save)
        self._task_meta: dict[str, dict[str, object]] = {}

        # Search state
        self._search_gen: int = 0
        self._search_stop: threading.Event | None = None
        self._last_query: str = ""
        self._all_tracks: list[FreeMusicTrack] = []
        self._source_counts: dict[str, int] = {}
        self._all_track_rows: dict[str, _AggregateTrackRow] = {}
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

        self._applied_theme_sig: tuple | None = None
        self._unbind_theme = _bind_theme_changed(self, "_apply_theme")
        self._apply_theme()
        self._refresh_empty_chips()
        self._refresh_history_ui()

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

    # ------------------------------------------------------------------ Prefs & history paths
    def _prefs_path(self) -> Path:
        return _cozone_app_dir() / _PREFS_FILENAME

    def _history_path(self) -> Path:
        return _cozone_app_dir() / _HISTORY_FILENAME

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
            _atomic_write_json(self._prefs_path(), self._prefs_data)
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
        for row in self._all_track_rows.values():
            if shiboken6.isValid(row):
                row.set_quality(q, is_global_sync=True)

    def naming_template(self) -> str:
        return self._naming_template

    def set_naming_template(self, template: str, *, persist: bool = True) -> None:
        tpl = normalize_naming_template(template)
        self._naming_template = tpl
        if persist:
            self._save_pref("naming_template", tpl)
        if hasattr(self, "template_combo") and shiboken6.isValid(self.template_combo):
            for i in range(self.template_combo.count()):
                if self.template_combo.itemData(i) == tpl:
                    self.template_combo.blockSignals(True)
                    self.template_combo.setCurrentIndex(i)
                    self.template_combo.blockSignals(False)
                    break

    def save_lrc_sidecar(self) -> bool:
        return self._save_lrc_sidecar

    def set_save_lrc_sidecar(self, enabled: bool, *, persist: bool = True) -> None:
        self._save_lrc_sidecar = bool(enabled)
        if persist:
            self._save_pref("save_lrc_sidecar", self._save_lrc_sidecar)
        if hasattr(self, "lrc_sidecar_chk") and shiboken6.isValid(self.lrc_sidecar_chk):
            self.lrc_sidecar_chk.blockSignals(True)
            self.lrc_sidecar_chk.setChecked(self._save_lrc_sidecar)
            self.lrc_sidecar_chk.blockSignals(False)

    def embed_lyrics(self) -> bool:
        return self._embed_lyrics

    def set_embed_lyrics(self, enabled: bool, *, persist: bool = True) -> None:
        self._embed_lyrics = bool(enabled)
        if persist:
            self._save_pref("embed_lyrics", self._embed_lyrics)
        if hasattr(self, "embed_lyrics_chk") and shiboken6.isValid(self.embed_lyrics_chk):
            self.embed_lyrics_chk.blockSignals(True)
            self.embed_lyrics_chk.setChecked(self._embed_lyrics)
            self.embed_lyrics_chk.blockSignals(False)

    def selected_platform_filter(self) -> str:
        return self._platform_filter

    def set_platform_filter(self, platform: str) -> None:
        p = str(platform or "all").strip().lower() or "all"
        self._platform_filter = p
        self._update_filter_pills_checked()
        if self._all_track_rows or not self._all_tracks:
            self._apply_platform_filter_visibility()
        else:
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

    def history_records(self) -> list[dict[str, object]]:
        return self._history_store.records()

    def is_history_panel_expanded(self) -> bool:
        return self._history_expanded

    def set_history_panel_expanded(self, expanded: bool) -> None:
        self._history_expanded = bool(expanded)
        if self._history_expanded:
            if self._history_rows_dirty or (not self._history_rows and self._history_store.counts()["total"] > 0):
                self._rebuild_history_rows()
                self._history_rows_dirty = False
            self.queue_dock.show()
            self.history_panel.show()
        else:
            self.history_panel.hide()
            s = self._queue.summary()
            counts = self._history_store.counts()
            if s.total == 0 and counts["total"] == 0:
                self.queue_dock.hide()
        self._sync_history_toggle_buttons()

    def toggle_history_panel(self) -> None:
        self.set_history_panel_expanded(not self._history_expanded)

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
        root.setContentsMargins(16, 12, 16, 12)
        root.setSpacing(10)

        # Top Search & Controls Card
        self.search_card = QFrame(self)
        self.search_card.setObjectName("musicDlSearchCard")
        sc_lay = QVBoxLayout(self.search_card)
        sc_lay.setContentsMargins(14, 12, 14, 10)
        sc_lay.setSpacing(8)

        # Row 1: Title + Destination + Sources + History Toggle
        head_row = QHBoxLayout()
        head_row.setContentsMargins(0, 0, 0, 0)
        head_row.setSpacing(8)

        title_col = QVBoxLayout()
        title_col.setContentsMargins(0, 0, 0, 0)
        title_col.setSpacing(2)

        self.page_title_lbl = QLabel("音乐下载器", self.search_card)
        self.page_title_lbl.setObjectName("musicDlPageTitle")
        tf = QFont(self.page_title_lbl.font())
        tf.setPointSizeF(max(12.5, tf.pointSizeF() + 2.5))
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
        self.open_dir_btn.setToolTip("打开当前下载文件夹")
        self.open_dir_btn.clicked.connect(lambda: _open_folder_in_explorer(self._download_dir))
        head_row.addWidget(self.open_dir_btn, 0, Qt.AlignVCenter)

        self.history_toggle_btn = QPushButton("下载记录", self.search_card)
        self.history_toggle_btn.setObjectName("musicDlHistoryToggleBtn")
        self.history_toggle_btn.setCheckable(True)
        self.history_toggle_btn.setMinimumHeight(30)
        self.history_toggle_btn.setCursor(Qt.PointingHandCursor)
        self.history_toggle_btn.setToolTip("展开或收起下载队列记录")
        self.history_toggle_btn.clicked.connect(self.toggle_history_panel)
        head_row.addWidget(self.history_toggle_btn, 0, Qt.AlignVCenter)
        sc_lay.addLayout(head_row)

        # Row 2: Primary Search Input + Quality Selector + Search CTA
        search_row = QHBoxLayout()
        search_row.setContentsMargins(0, 0, 0, 0)
        search_row.setSpacing(8)

        self.search_input = QLineEdit(self.search_card)
        self.search_input.setObjectName("musicDlSearchEdit")
        self.search_input.setAccessibleName("搜索歌曲、歌手或歌单链接")
        self.search_input.setMinimumHeight(36)
        self.search_input.setClearButtonEnabled(True)
        self.search_input.setPlaceholderText("")
        self.search_input.returnPressed.connect(self._on_search_clicked)
        search_row.addWidget(self.search_input, 1)

        self.quality_combo = QComboBox(self.search_card)
        self.quality_combo.setObjectName("musicDlQualityCombo")
        self.quality_combo.setMinimumWidth(136)
        self.quality_combo.setMinimumHeight(36)
        self.quality_combo.setCursor(Qt.PointingHandCursor)
        self.quality_combo.setToolTip("默认下载音质，单曲可另选")
        for q_key, q_label, _short in MD.MUSIC_QUALITY_TIERS:
            self.quality_combo.addItem(q_label, q_key)
        self.quality_combo.currentIndexChanged.connect(self._on_global_quality_changed)
        search_row.addWidget(self.quality_combo, 0, Qt.AlignVCenter)

        self.search_btn = QPushButton("搜索", self.search_card)
        self.search_btn.setObjectName("musicDlSearchBtn")
        self.search_btn.setMinimumWidth(82)
        self.search_btn.setMinimumHeight(36)
        self.search_btn.setCursor(Qt.PointingHandCursor)
        self.search_btn.clicked.connect(self._on_search_clicked)
        search_row.addWidget(self.search_btn, 0, Qt.AlignVCenter)
        sc_lay.addLayout(search_row)

        # Row 3: Naming Template + Lyrics & Folder Preferences
        prefs_row = QHBoxLayout()
        prefs_row.setContentsMargins(0, 0, 0, 0)
        prefs_row.setSpacing(10)

        self.template_lbl = QLabel("命名模板", self.search_card)
        self.template_lbl.setObjectName("musicDlPrefLbl")
        self.template_lbl.setTextFormat(Qt.PlainText)
        prefs_row.addWidget(self.template_lbl, 0, Qt.AlignVCenter)

        self.template_combo = QComboBox(self.search_card)
        self.template_combo.setObjectName("musicDlTemplateCombo")
        self.template_combo.setMinimumWidth(164)
        self.template_combo.setMinimumHeight(30)
        self.template_combo.setCursor(Qt.PointingHandCursor)
        self.template_combo.setToolTip("选择文件与目录命名模板")
        for tpl_key, tpl_label in MUSIC_NAMING_TEMPLATES:
            self.template_combo.addItem(tpl_label, tpl_key)
        self.template_combo.currentIndexChanged.connect(self._on_template_changed)
        prefs_row.addWidget(self.template_combo, 0, Qt.AlignVCenter)

        self.artist_folder_chk = QCheckBox("按歌手建目录", self.search_card)
        self.artist_folder_chk.setObjectName("musicDlArtistDirChk")
        self.artist_folder_chk.setChecked(self._organize_by_artist)
        self.artist_folder_chk.setToolTip("按歌手自动建子目录归类")
        self.artist_folder_chk.toggled.connect(self.set_organize_by_artist)
        prefs_row.addWidget(self.artist_folder_chk, 0, Qt.AlignVCenter)

        self.lrc_sidecar_chk = QCheckBox("保存 .lrc", self.search_card)
        self.lrc_sidecar_chk.setObjectName("musicDlLrcSidecarChk")
        self.lrc_sidecar_chk.setChecked(self._save_lrc_sidecar)
        self.lrc_sidecar_chk.setToolTip("下载同步保存 .lrc 歌词")
        self.lrc_sidecar_chk.toggled.connect(lambda checked: self.set_save_lrc_sidecar(checked))
        prefs_row.addWidget(self.lrc_sidecar_chk, 0, Qt.AlignVCenter)

        self.embed_lyrics_chk = QCheckBox("内嵌歌词", self.search_card)
        self.embed_lyrics_chk.setObjectName("musicDlEmbedLyricsChk")
        self.embed_lyrics_chk.setChecked(self._embed_lyrics)
        self.embed_lyrics_chk.setToolTip("向音频标签写入同步歌词")
        self.embed_lyrics_chk.toggled.connect(lambda checked: self.set_embed_lyrics(checked))
        prefs_row.addWidget(self.embed_lyrics_chk, 0, Qt.AlignVCenter)

        prefs_row.addStretch(1)
        sc_lay.addLayout(prefs_row)

        # Row 4: Search Status + Platform Filter Pills
        util_row = QHBoxLayout()
        util_row.setContentsMargins(0, 0, 0, 0)
        util_row.setSpacing(6)

        self.status_lbl = QLabel("输入歌名、歌手或歌单链接即可搜索并并发下载", self.search_card)
        self.status_lbl.setObjectName("musicDlStatusLbl")
        self.status_lbl.setTextFormat(Qt.PlainText)
        self.status_lbl.setMinimumWidth(0)
        util_row.addWidget(self.status_lbl, 1, Qt.AlignVCenter)

        self.filter_bar = QWidget(self.search_card)
        fb_lay = QHBoxLayout(self.filter_bar)
        fb_lay.setContentsMargins(4, 0, 0, 0)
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
        sc_lay.addLayout(util_row)

        root.addWidget(self.search_card, 0)

        # Compact Batch Selection Toolbar (shown whenever search/album/playlist results exist)
        self.batch_toolbar = QFrame(self)
        self.batch_toolbar.setObjectName("musicDlBatchToolbar")
        bt_lay = QHBoxLayout(self.batch_toolbar)
        bt_lay.setContentsMargins(12, 6, 12, 6)
        bt_lay.setSpacing(8)

        self.batch_summary_lbl = QLabel("共 0 首 · 已选 0 首", self.batch_toolbar)
        self.batch_summary_lbl.setObjectName("musicDlBatchSummary")
        self.batch_summary_lbl.setTextFormat(Qt.PlainText)
        bt_lay.addWidget(self.batch_summary_lbl, 1, Qt.AlignVCenter)

        self.select_all_btn = QPushButton("全选本页", self.batch_toolbar)
        self.select_all_btn.setObjectName("musicDlUtilBtn")
        self.select_all_btn.setMinimumHeight(28)
        self.select_all_btn.setCursor(Qt.PointingHandCursor)
        self.select_all_btn.setToolTip("全选或取消本页曲目")
        self.select_all_btn.clicked.connect(self._toggle_select_all)
        bt_lay.addWidget(self.select_all_btn, 0, Qt.AlignVCenter)

        self.select_lossless_btn = QPushButton("仅选无损", self.batch_toolbar)
        self.select_lossless_btn.setObjectName("musicDlUtilBtn")
        self.select_lossless_btn.setMinimumHeight(28)
        self.select_lossless_btn.setCursor(Qt.PointingHandCursor)
        self.select_lossless_btn.setToolTip("仅勾选含无损音源曲目")
        self.select_lossless_btn.clicked.connect(self._select_lossless_only)
        bt_lay.addWidget(self.select_lossless_btn, 0, Qt.AlignVCenter)

        self.invert_select_btn = QPushButton("反选", self.batch_toolbar)
        self.invert_select_btn.setObjectName("musicDlUtilBtn")
        self.invert_select_btn.setMinimumHeight(28)
        self.invert_select_btn.setCursor(Qt.PointingHandCursor)
        self.invert_select_btn.setToolTip("反转当前页勾选状态")
        self.invert_select_btn.clicked.connect(self._invert_selection)
        bt_lay.addWidget(self.invert_select_btn, 0, Qt.AlignVCenter)

        self.batch_dl_btn = QPushButton("批量下载所选", self.batch_toolbar)
        self.batch_dl_btn.setObjectName("musicDlBatchBtn")
        self.batch_dl_btn.setAccessibleName("批量下载所选")
        self.batch_dl_btn.setMinimumHeight(28)
        self.batch_dl_btn.setCursor(Qt.PointingHandCursor)
        self.batch_dl_btn.setToolTip("批量下载所选曲目")
        self.batch_dl_btn.clicked.connect(self._download_selected_tracks)
        bt_lay.addWidget(self.batch_dl_btn, 0, Qt.AlignVCenter)

        self.batch_toolbar.hide()
        root.addWidget(self.batch_toolbar, 0)

        # Results Scroll Area
        self.results_scroll = QScrollArea(self)
        self.results_scroll.setObjectName("musicDlResultsScroll")
        self.results_scroll.setWidgetResizable(True)
        self.results_scroll.setFrameShape(QFrame.NoFrame)

        self.results_container = QWidget(self.results_scroll)
        self.results_container.setObjectName("musicDlResultsContainer")
        self.results_lay = QVBoxLayout(self.results_container)
        self.results_lay.setContentsMargins(0, 2, 0, 6)
        self.results_lay.setSpacing(6)

        # Clean Idle / Empty Onboarding Panel (quick history + seed chips)
        self.empty_panel = QFrame(self.results_container)
        self.empty_panel.setObjectName("musicDlEmptyPanel")
        self.empty_panel.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Minimum)
        ep_lay = QVBoxLayout(self.empty_panel)
        ep_lay.setContentsMargins(20, 22, 20, 24)
        ep_lay.setSpacing(12)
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
        rg_lay.setContentsMargins(0, 4, 0, 2)
        rg_lay.setSpacing(6)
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
        sg_lay.setContentsMargins(0, 4, 0, 2)
        sg_lay.setSpacing(6)
        self.seed_hdr = QLabel("热门试音快捷搜", self.seed_group)
        self.seed_hdr.setObjectName("musicDlChipHdr")
        self.seed_hdr.setAlignment(Qt.AlignCenter)
        sg_lay.addWidget(self.seed_hdr)
        seed_chips_row = QHBoxLayout()
        seed_chips_row.setContentsMargins(0, 2, 0, 2)
        seed_chips_row.setSpacing(6)
        seed_chips_row.setAlignment(Qt.AlignCenter)
        for q_text in _QUICK_SEED_QUERIES:
            chip = QPushButton(q_text, self.seed_group)
            chip.setObjectName("musicDlQuickChip")
            chip.setMinimumHeight(30)
            chip.setCursor(Qt.PointingHandCursor)
            chip.clicked.connect(lambda _c=False, kw=q_text: self.search_keyword(kw))
            seed_chips_row.addWidget(chip)
        sg_lay.addLayout(seed_chips_row)
        ep_lay.addWidget(self.seed_group)

        self.results_lay.addWidget(self.empty_panel)
        self.results_lay.addStretch(1)
        self.results_scroll.setWidget(self.results_container)
        root.addWidget(self.results_scroll, 1)

        # Bottom Live Concurrent Queue & Persistent History Dock
        self.queue_dock = QFrame(self)
        self.queue_dock.setObjectName("musicDlQueueDock")
        qd_lay = QVBoxLayout(self.queue_dock)
        qd_lay.setContentsMargins(12, 10, 12, 10)
        qd_lay.setSpacing(8)

        qd_top = QHBoxLayout()
        qd_top.setContentsMargins(0, 0, 0, 0)
        qd_top.setSpacing(8)

        self.queue_toggle_btn = QPushButton("展开记录", self.queue_dock)
        self.queue_toggle_btn.setObjectName("musicDlQueueToggleBtn")
        self.queue_toggle_btn.setCheckable(True)
        self.queue_toggle_btn.setMinimumHeight(26)
        self.queue_toggle_btn.setCursor(Qt.PointingHandCursor)
        self.queue_toggle_btn.setToolTip("展开或折叠下载历史列表")
        self.queue_toggle_btn.clicked.connect(self.toggle_history_panel)
        qd_top.addWidget(self.queue_toggle_btn, 0)

        self.queue_title_lbl = QLabel("下载队列就绪", self.queue_dock)
        self.queue_title_lbl.setObjectName("musicDlQueueTitle")
        self.queue_title_lbl.setTextFormat(Qt.PlainText)
        self.queue_title_lbl.setMinimumWidth(0)
        qd_top.addWidget(self.queue_title_lbl, 1)

        self.queue_speed_lbl = QLabel("", self.queue_dock)
        self.queue_speed_lbl.setObjectName("musicDlQueueSpeed")
        self.queue_speed_lbl.setFont(mono_font(9.0, bold=True))
        self.queue_speed_lbl.hide()
        qd_top.addWidget(self.queue_speed_lbl, 0)

        self.retry_failed_btn = QPushButton("重试失败", self.queue_dock)
        self.retry_failed_btn.setObjectName("musicDlQueueActionBtn")
        self.retry_failed_btn.setMinimumHeight(26)
        self.retry_failed_btn.setCursor(Qt.PointingHandCursor)
        self.retry_failed_btn.setToolTip("重新下载全部失败任务")
        self.retry_failed_btn.clicked.connect(self._retry_all_failed)
        self.retry_failed_btn.hide()
        qd_top.addWidget(self.retry_failed_btn, 0)

        self.clear_completed_btn = QPushButton("清空已完成", self.queue_dock)
        self.clear_completed_btn.setObjectName("musicDlQueueActionBtn")
        self.clear_completed_btn.setMinimumHeight(26)
        self.clear_completed_btn.setCursor(Qt.PointingHandCursor)
        self.clear_completed_btn.setToolTip("清理已完成的历史记录")
        self.clear_completed_btn.clicked.connect(self._clear_completed_history)
        self.clear_completed_btn.hide()
        qd_top.addWidget(self.clear_completed_btn, 0)

        self.locate_latest_btn = QPushButton("定位文件", self.queue_dock)
        self.locate_latest_btn.setObjectName("musicDlQueueActionBtn")
        self.locate_latest_btn.setMinimumHeight(26)
        self.locate_latest_btn.setCursor(Qt.PointingHandCursor)
        self.locate_latest_btn.setToolTip("定位最近下载完成的音频")
        self.locate_latest_btn.clicked.connect(lambda: self.locate_history_file())
        self.locate_latest_btn.hide()
        qd_top.addWidget(self.locate_latest_btn, 0)

        self.cancel_all_btn = QPushButton("全部取消", self.queue_dock)
        self.cancel_all_btn.setObjectName("musicDlQueueCancelBtn")
        self.cancel_all_btn.setMinimumHeight(26)
        self.cancel_all_btn.setCursor(Qt.PointingHandCursor)
        self.cancel_all_btn.setToolTip("取消全部进行中的任务")
        self.cancel_all_btn.clicked.connect(self._cancel_all_downloads)
        self.cancel_all_btn.hide()
        qd_top.addWidget(self.cancel_all_btn, 0)

        self.clear_done_btn = QPushButton("收起", self.queue_dock)
        self.clear_done_btn.setObjectName("musicDlQueueActionBtn")
        self.clear_done_btn.setMinimumHeight(26)
        self.clear_done_btn.setCursor(Qt.PointingHandCursor)
        self.clear_done_btn.setToolTip("收起底部下载队列栏")
        self.clear_done_btn.clicked.connect(self._dismiss_queue_dock)
        self.clear_done_btn.hide()
        qd_top.addWidget(self.clear_done_btn, 0)
        qd_lay.addLayout(qd_top)

        self.queue_progress = QProgressBar(self.queue_dock)
        self.queue_progress.setObjectName("musicDlQueueProgress")
        self.queue_progress.setFixedHeight(7)
        self.queue_progress.setTextVisible(False)
        self.queue_progress.setRange(0, 100)
        self.queue_progress.hide()
        qd_lay.addWidget(self.queue_progress)

        # Collapsible Persistent History Panel
        self.history_panel = QFrame(self.queue_dock)
        self.history_panel.setObjectName("musicDlHistoryPanel")
        hp_lay = QVBoxLayout(self.history_panel)
        hp_lay.setContentsMargins(0, 4, 0, 0)
        hp_lay.setSpacing(6)

        self.history_scroll = QScrollArea(self.history_panel)
        self.history_scroll.setObjectName("musicDlHistoryScroll")
        self.history_scroll.setWidgetResizable(True)
        self.history_scroll.setFrameShape(QFrame.NoFrame)
        self.history_scroll.setMaximumHeight(168)

        self.history_container = QWidget(self.history_scroll)
        self.history_container.setObjectName("musicDlHistoryContainer")
        self.history_lay = QVBoxLayout(self.history_container)
        self.history_lay.setContentsMargins(0, 0, 0, 0)
        self.history_lay.setSpacing(5)

        self.history_empty_lbl = QLabel("暂无下载记录", self.history_container)
        self.history_empty_lbl.setObjectName("musicDlHistoryEmpty")
        self.history_empty_lbl.setTextFormat(Qt.PlainText)
        self.history_empty_lbl.setAlignment(Qt.AlignCenter)
        self.history_lay.addWidget(self.history_empty_lbl)
        self.history_lay.addStretch(1)

        self.history_scroll.setWidget(self.history_container)
        hp_lay.addWidget(self.history_scroll)

        self.history_cap_lbl = QLabel("", self.history_panel)
        self.history_cap_lbl.setObjectName("musicDlHistoryCap")
        self.history_cap_lbl.setTextFormat(Qt.PlainText)
        self.history_cap_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.history_cap_lbl.hide()
        hp_lay.addWidget(self.history_cap_lbl)

        self.history_panel.hide()
        qd_lay.addWidget(self.history_panel)

        self.queue_dock.hide()
        root.addWidget(self.queue_dock, 0)

        # Sync initial dropdown values without touching disk on pure reads
        self.set_selected_quality(self._quality, persist=False)
        self.set_naming_template(self._naming_template, persist=False)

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
            btn = QPushButton(kw[:20], self.recent_group)
            btn.setObjectName("musicDlQuickChip")
            btn.setMinimumHeight(30)
            btn.setCursor(Qt.PointingHandCursor)
            btn.setToolTip("搜索此历史词")
            btn.clicked.connect(lambda _c=False, text=kw: self.search_keyword(text))
            self.recent_chips_row.addWidget(btn)
        self.recent_group.show()

    def _apply_theme(self) -> None:
        if self._closed or not shiboken6.isValid(self):
            return
        theme_sig = (
            0,
            round(float(self.devicePixelRatioF() or 1.0), 2),
            (
                studio_theme.name,
                studio_theme.accent_key,
                studio_theme.density,
                int(getattr(studio_theme, "scale_pct", 100) or 100),
            ),
            self._source,
        )
        if theme_sig == self._applied_theme_sig:
            return
        self._applied_theme_sig = theme_sig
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
        ok_bg = t("ok_bg")
        warn = t("warn")
        danger = t("err")
        err_bg = t("err_bg")

        qss = (
            f"""
            QWidget#musicDownloaderPage {{
                background: {bg};
                color: {text};
            }}
            QFrame#musicDlSearchCard, QFrame#musicDlQueueDock,
            QFrame#musicDlEmptyPanel, QFrame#musicDlBatchToolbar {{
                background: {surface};
                border: 1px solid {border};
                border-radius: 12px;
            }}
            QFrame#musicDlHistoryPanel {{
                background: transparent;
                border: none;
            }}
            QLabel#musicDlPageTitle, QLabel#musicDlEmptyTitle,
            QLabel#musicDlRowTitle, QLabel#musicDlHistoryTitle {{
                color: {text};
                background: transparent;
            }}
            QLabel#musicDlPageSub, QLabel#musicDlStatusLbl, QLabel#musicDlEmptyHint,
            QLabel#musicDlChipHdr, QLabel#musicDlRowSub, QLabel#musicDlRowIdx,
            QLabel#musicDlRowDur, QLabel#musicDlPrefLbl, QLabel#musicDlBatchSummary,
            QLabel#musicDlHistoryDetail, QLabel#musicDlHistoryEmpty, QLabel#musicDlHistoryCap {{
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
            QComboBox#musicDlQualityCombo, QComboBox#musicDlRowQuality,
            QComboBox#musicDlTemplateCombo {{
                background: {surface2};
                color: {text};
                border: 1px solid {border_strong};
                border-radius: 8px;
                padding: 3px 10px;
            }}
            QComboBox#musicDlQualityCombo:hover, QComboBox#musicDlRowQuality:hover,
            QComboBox#musicDlTemplateCombo:hover {{
                border-color: {accent};
            }}
            QComboBox#musicDlQualityCombo QAbstractItemView,
            QComboBox#musicDlRowQuality QAbstractItemView,
            QComboBox#musicDlTemplateCombo QAbstractItemView {{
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
                padding: 4px 12px;
                font-weight: 600;
            }}
            QPushButton#musicDlSearchBtn:hover, QPushButton#musicDlBatchBtn:hover {{
                background: {accent_hover};
            }}
            QPushButton#musicDlSourcesBtn, QPushButton#musicDlDirBtn, QPushButton#musicDlOpenDirBtn,
            QPushButton#musicDlUtilBtn, QPushButton#musicDlQuickChip, QPushButton#musicDlQueueActionBtn,
            QPushButton#musicDlHistoryToggleBtn, QPushButton#musicDlQueueToggleBtn {{
                background: {surface2};
                color: {text2};
                border: 1px solid {border_strong};
                border-radius: 8px;
                padding: 4px 10px;
            }}
            QPushButton#musicDlSourcesBtn:hover, QPushButton#musicDlDirBtn:hover,
            QPushButton#musicDlOpenDirBtn:hover, QPushButton#musicDlUtilBtn:hover,
            QPushButton#musicDlQuickChip:hover, QPushButton#musicDlQueueActionBtn:hover,
            QPushButton#musicDlHistoryToggleBtn:hover, QPushButton#musicDlQueueToggleBtn:hover {{
                border-color: {accent};
                color: {text};
            }}
            QPushButton#musicDlHistoryToggleBtn:checked, QPushButton#musicDlQueueToggleBtn:checked {{
                background: {accent_tint};
                color: {accent};
                border-color: {accent};
                font-weight: 600;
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
            QCheckBox#musicDlArtistDirChk, QCheckBox#musicDlLrcSidecarChk,
            QCheckBox#musicDlEmbedLyricsChk {{
                color: {text2};
                spacing: 6px;
            }}
            QScrollArea#musicDlResultsScroll, QWidget#musicDlResultsContainer,
            QScrollArea#musicDlHistoryScroll, QWidget#musicDlHistoryContainer {{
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
            QFrame#musicDlHistoryRow {{
                background: {surface2};
                border: 1px solid {border};
                border-radius: 8px;
            }}
            QLabel#musicDlQualityBadge {{
                background: {surface2};
                color: {muted};
                border: 1px solid {border_strong};
                border-radius: 6px;
                padding: 2px 7px;
                font-weight: 600;
            }}
            QLabel#musicDlQualityBadge[lossless="true"] {{
                background: {accent_tint};
                color: {accent};
                border: 1px solid {accent};
            }}
            QLabel#musicDlHistoryBadge {{
                background: {accent_tint};
                color: {accent};
                border-radius: 6px;
                padding: 2px 7px;
                font-weight: 600;
            }}
            QLabel#musicDlHistoryBadge[tone="ok"] {{
                background: {ok_bg};
                color: {ok};
            }}
            QLabel#musicDlHistoryBadge[tone="danger"] {{
                background: {err_bg};
                color: {danger};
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
            QPushButton#musicDlRowBtn, QPushButton#musicDlHistoryRowBtn {{
                background: {accent_tint};
                color: {accent};
                border: 1px solid {accent};
                border-radius: 8px;
                padding: 3px 10px;
                font-weight: 600;
            }}
            QPushButton#musicDlRowBtn:hover, QPushButton#musicDlHistoryRowBtn:hover {{
                background: {accent};
                color: {accent_text};
            }}
            QPushButton#musicDlRowBtn[tone="done"], QPushButton#musicDlHistoryRowBtn[tone="done"] {{
                background: {ok_bg};
                color: {ok};
                border: 1px solid {ok};
            }}
            QPushButton#musicDlRowBtn[tone="done"]:hover, QPushButton#musicDlHistoryRowBtn[tone="done"]:hover {{
                background: {ok};
                color: {accent_text};
            }}
            QPushButton#musicDlRowBtn[tone="cancel"], QPushButton#musicDlQueueCancelBtn {{
                background: {err_bg};
                color: {danger};
                border: 1px solid {danger};
                border-radius: 8px;
                padding: 3px 10px;
                font-weight: 600;
            }}
            QPushButton#musicDlRowBtn[tone="cancel"]:hover, QPushButton#musicDlQueueCancelBtn:hover {{
                background: {danger};
                color: {accent_text};
            }}
            QPushButton#musicDlRowBtn[tone="retry"], QPushButton#musicDlHistoryRowBtn[tone="retry"] {{
                background: {surface2};
                color: {warn};
                border: 1px solid {warn};
            }}
            QPushButton#musicDlRowBtn[tone="retry"]:hover, QPushButton#musicDlHistoryRowBtn[tone="retry"]:hover {{
                background: {warn};
                color: {accent_text};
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
        if self.styleSheet() != qss:
            self.setStyleSheet(qss)

    # ------------------------------------------------------------------ Actions & Search
    def _on_global_quality_changed(self, _index: int) -> None:
        q = MD.normalize_quality(str(self.quality_combo.currentData() or MD.DEFAULT_DOWNLOAD_QUALITY))
        self._quality = q
        self._save_pref("default_quality", q)
        for row in self._all_track_rows.values():
            if shiboken6.isValid(row):
                row.set_quality(q, is_global_sync=True)

    def _on_template_changed(self, _index: int) -> None:
        tpl = normalize_naming_template(str(self.template_combo.currentData() or DEFAULT_NAMING_TEMPLATE))
        self._naming_template = tpl
        self._save_pref("naming_template", tpl)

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

        threading.Thread(target=_worker, name=f"music-search-{gen}", daemon=True).start()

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
        for row in self._all_track_rows.values():
            if shiboken6.isValid(row):
                row.setParent(None)
                row.deleteLater()
        self._all_track_rows.clear()
        self._track_rows.clear()

    def _row_matches_filter(self, row: _AggregateTrackRow) -> bool:
        return self._platform_filter == "all" or str(row.track.source or "").lower() == self._platform_filter

    def _visible_track_rows(self) -> list[_AggregateTrackRow]:
        return [
            r
            for r in self._track_rows.values()
            if shiboken6.isValid(r) and self._row_matches_filter(r)
        ]

    def _apply_platform_filter_visibility(self) -> None:
        self.results_container.setUpdatesEnabled(False)
        try:
            visible_map: dict[str, _AggregateTrackRow] = {}
            for tid, row in self._all_track_rows.items():
                if not shiboken6.isValid(row):
                    continue
                visible = self._row_matches_filter(row)
                row.setVisible(visible)
                if visible:
                    visible_map[tid] = row
            self._track_rows = visible_map
            has_rows = bool(visible_map)
            self.empty_panel.setVisible(not has_rows)
            self.batch_toolbar.setVisible(has_rows)
        finally:
            self.results_container.setUpdatesEnabled(True)
        self._update_batch_button()

    def _rebuild_visible_rows(self) -> None:
        self.results_container.setUpdatesEnabled(False)
        try:
            self._clear_track_rows()
            tracks = list(self._all_tracks)
            if not tracks:
                self.empty_panel.setVisible(True)
                self.batch_toolbar.setVisible(False)
                self._update_batch_button()
                return

            # Insert all track rows once before the trailing stretch; platform filter toggles visibility in-place
            insert_pos = max(0, self.results_lay.count() - 1)
            for idx, track in enumerate(tracks):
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
                visible = self._row_matches_filter(row)
                row.setVisible(visible)
                self.results_lay.insertWidget(insert_pos + idx, row)
                self._all_track_rows[track.track_id] = row
                if visible:
                    self._track_rows[track.track_id] = row

            has_rows = bool(self._track_rows)
            self.empty_panel.setVisible(not has_rows)
            self.batch_toolbar.setVisible(has_rows)
        finally:
            self.results_container.setUpdatesEnabled(True)

        self._update_batch_button()

    # ------------------------------------------------------------------ Batch Selection
    def selected_track_ids(self) -> list[str]:
        return [
            r.track_id
            for r in self._visible_track_rows()
            if r.check.isChecked()
        ]

    def _update_batch_button(self) -> None:
        rows = self._visible_track_rows()
        total = len(rows)
        checked = sum(1 for r in rows if r.check.isChecked())
        lossless_n = sum(1 for r in rows if _track_is_lossless(r.track))
        self.batch_summary_lbl.setText(f"共 {total} 首（无损 {lossless_n}）· 已选 {checked} 首")
        if checked > 0:
            self.batch_dl_btn.setText(f"批量下载 ({checked})")
            self.batch_dl_btn.setEnabled(True)
        else:
            self.batch_dl_btn.setText("批量下载所选")
            self.batch_dl_btn.setEnabled(bool(rows))
        self.select_all_btn.setText("取消全选" if (rows and checked == total) else "全选本页")
        self.select_lossless_btn.setEnabled(lossless_n > 0)
        self.invert_select_btn.setEnabled(bool(rows))

    def _toggle_select_all(self) -> None:
        rows = self._visible_track_rows()
        if not rows:
            return
        all_checked = all(r.check.isChecked() for r in rows)
        for r in rows:
            r.check.blockSignals(True)
            r.check.setChecked(not all_checked)
            r.check.blockSignals(False)
        self._update_batch_button()

    select_all_page = _toggle_select_all

    def _select_lossless_only(self) -> None:
        rows = self._visible_track_rows()
        if not rows:
            return
        matched = 0
        for r in rows:
            is_ll = _track_is_lossless(r.track)
            if is_ll:
                matched += 1
            r.check.blockSignals(True)
            r.check.setChecked(is_ll)
            r.check.blockSignals(False)
        self._update_batch_button()
        if matched == 0:
            self._toast("当前页暂无无损音质曲目")

    select_lossless_only = _select_lossless_only

    def _invert_selection(self) -> None:
        rows = self._visible_track_rows()
        if not rows:
            return
        for r in rows:
            r.check.blockSignals(True)
            r.check.setChecked(not r.check.isChecked())
            r.check.blockSignals(False)
        self._update_batch_button()

    invert_selection = _invert_selection

    # ------------------------------------------------------------------ Concurrent Downloads
    def _build_enqueue_kwargs(
        self,
        *,
        dest_dir: Path,
        quality: str,
        organize_by_artist: bool,
        naming_template: str,
        save_lrc_sidecar: bool,
        embed_lyrics: bool,
        track_number: int = 0,
    ) -> dict[str, object]:
        """Build kwargs compatible with both Wave-1 core and Wave-2 C06 extensions."""
        kwargs: dict[str, object] = {
            "dest_dir": dest_dir,
            "quality": quality,
            "skip_existing": True,
            "organize_by_artist": organize_by_artist,
            "embed_metadata": True,
            "fetch_cover": True,
        }
        try:
            sig = inspect.signature(self._queue.enqueue)
            params = sig.parameters
            accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            optional_map: dict[str, object] = {
                "naming_template": normalize_naming_template(naming_template),
                "track_number": max(0, int(track_number or 0)),
                "save_lrc_sidecar": bool(save_lrc_sidecar),
                "embed_lyrics": bool(embed_lyrics),
            }
            for key, val in optional_map.items():
                if accepts_var_kw or key in params:
                    kwargs[key] = val
            # Alternate alias support for C06 (lrc_sidecar / fetch_lyrics) and legacy mocks
            if not accepts_var_kw:
                if "lrc_sidecar" in params and "save_lrc_sidecar" not in kwargs:
                    kwargs["lrc_sidecar"] = bool(save_lrc_sidecar)
                elif "write_lrc_sidecar" in params and "save_lrc_sidecar" not in kwargs:
                    kwargs["write_lrc_sidecar"] = bool(save_lrc_sidecar)
                elif "write_lrc" in params and "save_lrc_sidecar" not in kwargs:
                    kwargs["write_lrc"] = bool(save_lrc_sidecar)
                if "fetch_lyrics" in params and (bool(save_lrc_sidecar) or bool(embed_lyrics)):
                    kwargs["fetch_lyrics"] = True
        except (TypeError, ValueError):
            pass
        return kwargs

    def _enqueue_track(
        self,
        track: FreeMusicTrack,
        quality: str,
        *,
        track_number: int = 0,
        dest_dir: Path | None = None,
        naming_template: str | None = None,
        save_lrc_sidecar: bool | None = None,
        embed_lyrics: bool | None = None,
        organize_by_artist: bool | None = None,
    ) -> str | None:
        target_dir = Path(dest_dir) if dest_dir is not None else self._download_dir
        tpl = normalize_naming_template(naming_template if naming_template is not None else self._naming_template)
        lrc_side = self._save_lrc_sidecar if save_lrc_sidecar is None else bool(save_lrc_sidecar)
        emb_lrc = self._embed_lyrics if embed_lyrics is None else bool(embed_lyrics)
        org_artist = self._organize_by_artist if organize_by_artist is None else bool(organize_by_artist)

        kwargs = self._build_enqueue_kwargs(
            dest_dir=target_dir,
            quality=quality,
            organize_by_artist=org_artist,
            naming_template=tpl,
            save_lrc_sidecar=lrc_side,
            embed_lyrics=emb_lrc,
            track_number=track_number,
        )
        try:
            task_id = self._queue.enqueue(track, **kwargs)
        except Exception as exc:  # noqa: BLE001
            self._toast(f"加入下载队列失败：{exc}")
            return None

        if task_id:
            norm_q = MD.normalize_quality(quality)
            existing_snap = self._track_snapshots.get(track.track_id)
            if existing_snap is None or existing_snap.task_id != task_id:
                self._track_snapshots[track.track_id] = MD.DownloadTaskSnapshot(
                    task_id=task_id,
                    track=track,
                    requested_quality=norm_q,
                    state="queued",
                    stage_text="排队中…",
                )
            meta = {
                "dest_dir": str(target_dir),
                "naming_template": tpl,
                "save_lrc_sidecar": lrc_side,
                "embed_lyrics": emb_lrc,
                "organize_by_artist": org_artist,
            }
            self._task_meta[task_id] = meta
            self._record_history_entry(
                record_id=task_id,
                track=track,
                requested_quality=norm_q,
                state="pending",
                stage_text="排队中…",
                meta=meta,
            )
        return task_id

    def _on_row_download_requested(self, track_id: str, quality: str) -> None:
        row = self._track_rows.get(track_id)
        if row is None or not shiboken6.isValid(row):
            return
        self._enqueue_track(row.track, quality, track_number=row.row_index + 1)

    def _on_row_cancel_requested(self, task_id: str) -> None:
        self._queue.cancel_task(task_id)

    def _download_selected_tracks(self) -> None:
        rows = self._visible_track_rows()
        picked = [r for r in rows if r.check.isChecked()]
        if not picked:
            picked = rows
        if not picked:
            return
        count = 0
        prev_batch = self._batch_enqueuing
        self._batch_enqueuing = True
        try:
            for row in picked:
                if self._enqueue_track(row.track, row.selected_quality(), track_number=row.row_index + 1):
                    count += 1
        finally:
            self._batch_enqueuing = prev_batch
        if not self._batch_enqueuing:
            if self._history_save_dirty and not self._closed and not self._history_save_timer.isActive():
                self._history_save_timer.start()
            self._refresh_history_ui()
        if count > 0:
            self._toast(f"已将 {count} 首加入并发下载队列（最多 {self._queue.max_workers} 路并发）")

    def _retry_history_record(self, record_id: str) -> bool:
        rec = self._history_store.get(record_id)
        if rec is None:
            return False
        track = _track_from_history_record(rec)
        dest_str = str(rec.get("dest_dir") or "").strip()
        dest_path = Path(dest_str) if (dest_str and Path(dest_str).parent.exists()) else self._download_dir
        self._history_store.remove(record_id, persist=False)
        self._schedule_history_save()
        task_id = self._enqueue_track(
            track,
            str(rec.get("requested_quality") or self._quality),
            dest_dir=dest_path,
            naming_template=str(rec.get("naming_template") or self._naming_template),
            save_lrc_sidecar=bool(rec.get("save_lrc_sidecar", self._save_lrc_sidecar)),
            embed_lyrics=bool(rec.get("embed_lyrics", self._embed_lyrics)),
            organize_by_artist=bool(rec.get("organize_by_artist", self._organize_by_artist)),
        )
        if not self._batch_enqueuing:
            self._refresh_history_ui()
        return bool(task_id)

    def _retry_all_failed(self) -> int:
        prev_batch = self._batch_enqueuing
        self._batch_enqueuing = True
        try:
            # 1. Retry failed tasks currently tracked by the live queue
            live_requeued = self._queue.retry_failed()
            retried_track_ids: set[str] = set()
            for tid in live_requeued:
                snap = next((s for s in self._track_snapshots.values() if s.task_id == tid), None)
                if snap is not None:
                    retried_track_ids.add(snap.track.track_id)

            # 2. Retry any persisted failed records (e.g. surviving restart)
            persisted_failed = [r for r in self._history_store.records() if r.get("state") == "failed"]
            extra_count = 0
            for rec in persisted_failed:
                rid = str(rec.get("record_id") or "")
                tid = str(rec.get("track_id") or "")
                if tid and (tid in retried_track_ids or self._queue.active_task_for_track(tid) is not None):
                    self._history_store.remove(rid, persist=False)
                    self._schedule_history_save()
                    continue
                if self._retry_history_record(rid):
                    extra_count += 1
                    if tid:
                        retried_track_ids.add(tid)
        finally:
            self._batch_enqueuing = prev_batch

        total = len(live_requeued) + extra_count
        if not self._batch_enqueuing:
            if self._history_save_dirty and not self._closed and not self._history_save_timer.isActive():
                self._history_save_timer.start()
            self._refresh_history_ui()
        if total > 0:
            self._toast(f"已重新加入 {total} 首失败任务")
        return total

    retry_failed_downloads = _retry_all_failed

    def _clear_completed_history(self) -> int:
        removed = self._history_store.clear_completed(persist=False)
        if removed > 0:
            self._schedule_history_save()
        s = self._queue.summary()
        if s.active == 0 and s.queued == 0 and s.failed == 0:
            self._queue.clear_finished()
        self._refresh_history_ui()
        if removed > 0:
            self._toast(f"已清空 {removed} 条已完成记录")
        return removed

    clear_completed_history = _clear_completed_history

    def locate_history_file(self, record_id: str = "") -> bool:
        target: Path | None = None
        if record_id:
            rec = self._history_store.get(record_id)
            if rec is not None and rec.get("saved_path"):
                target = Path(str(rec["saved_path"]))
        if target is None:
            target = self._history_store.latest_completed_path()
        if target is None:
            for snap in reversed(list(self._track_snapshots.values())):
                if snap.result is not None and snap.result.saved_paths:
                    target = Path(snap.result.saved_paths[0])
                    break
        if target is None:
            self._toast("暂无可定位的已完成音频文件")
            return False
        _reveal_file_in_explorer(target)
        return True

    def _cancel_all_downloads(self) -> None:
        n = self._queue.cancel_all()
        if n > 0:
            self._toast(f"已取消 {n} 个下载任务")

    def _dismiss_queue_dock(self) -> None:
        self._queue.clear_finished()
        self._history_expanded = False
        self.history_panel.hide()
        self.queue_dock.hide()
        self._sync_history_toggle_buttons()

    # ------------------------------------------------------------------ History persistence & UI sync
    def _schedule_history_save(self) -> None:
        self._history_save_dirty = True
        if self._batch_enqueuing or self._closed:
            return
        if not self._history_save_timer.isActive():
            self._history_save_timer.start()

    def _flush_history_save(self) -> None:
        if hasattr(self, "_history_save_timer") and self._history_save_timer.isActive():
            self._history_save_timer.stop()
        if not self._history_save_dirty:
            return
        self._history_save_dirty = False
        self._history_store.save()

    def _record_history_entry(
        self,
        *,
        record_id: str,
        track: FreeMusicTrack,
        requested_quality: str,
        state: str,
        stage_text: str,
        meta: dict[str, object] | None = None,
        result: MD.MusicDownloadResult | None = None,
    ) -> None:
        info = meta or self._task_meta.get(record_id) or {}
        saved_path = ""
        actual_quality = requested_quality
        quality_label = MD.quality_short_badge(requested_quality)
        total_bytes = 0
        error_txt = ""
        if result is not None:
            if result.saved_paths:
                saved_path = str(result.saved_paths[0])
            if result.actual_quality:
                actual_quality = result.actual_quality
            if result.quality_label:
                quality_label = result.quality_label
            total_bytes = max(0, int(result.total_bytes or 0))
            error_txt = str(result.error or "")

        self._history_store.upsert(
            {
                "record_id": record_id,
                "track_id": track.track_id,
                "source": track.source,
                "rid": track.rid,
                "title": track.title,
                "artist": track.artist,
                "album": track.album,
                "duration_s": int(track.duration_s or 0),
                "cover_url": track.cover_url,
                "source_label": track.source_label,
                "quality_hint": track.quality_hint,
                "requested_quality": requested_quality,
                "actual_quality": actual_quality,
                "quality_label": quality_label,
                "naming_template": info.get("naming_template", self._naming_template),
                "save_lrc_sidecar": bool(info.get("save_lrc_sidecar", self._save_lrc_sidecar)),
                "embed_lyrics": bool(info.get("embed_lyrics", self._embed_lyrics)),
                "organize_by_artist": bool(info.get("organize_by_artist", self._organize_by_artist)),
                "dest_dir": str(info.get("dest_dir") or self._download_dir),
                "saved_path": saved_path,
                "state": _snapshot_state_to_history(state),
                "stage_text": stage_text,
                "error": error_txt,
                "total_bytes": total_bytes,
                "updated_at": time.time(),
            },
            persist=False,
        )
        self._schedule_history_save()
        if not self._batch_enqueuing:
            self._refresh_history_ui()
        else:
            self._history_rows_dirty = True

    def _sync_history_toggle_buttons(self) -> None:
        counts = self._history_store.counts()
        total = counts["total"]
        if hasattr(self, "history_toggle_btn") and shiboken6.isValid(self.history_toggle_btn):
            self.history_toggle_btn.setText(f"下载记录 ({total})" if total > 0 else "下载记录")
            self.history_toggle_btn.blockSignals(True)
            self.history_toggle_btn.setChecked(self._history_expanded)
            self.history_toggle_btn.blockSignals(False)
        if hasattr(self, "queue_toggle_btn") and shiboken6.isValid(self.queue_toggle_btn):
            self.queue_toggle_btn.setText("收起记录" if self._history_expanded else "展开记录")
            self.queue_toggle_btn.blockSignals(True)
            self.queue_toggle_btn.setChecked(self._history_expanded)
            self.queue_toggle_btn.blockSignals(False)

    def _rebuild_history_rows(self) -> None:
        self.history_container.setUpdatesEnabled(False)
        try:
            for row in self._history_rows:
                if shiboken6.isValid(row):
                    row.setParent(None)
                    row.deleteLater()
            self._history_rows.clear()

            records = self._history_store.records()
            self.history_empty_lbl.setVisible(not records)
            if not records:
                self.history_cap_lbl.hide()
                return

            shown = records[:_HISTORY_VISIBLE_LIMIT]
            insert_pos = max(0, self.history_lay.count() - 1)
            for idx, rec in enumerate(shown):
                tid = str(rec.get("track_id") or "")
                is_active = bool(tid and self._queue.active_task_for_track(tid) is not None)
                row = _HistoryRecordRow(rec, is_active=is_active, parent=self.history_container)
                row.retry_requested.connect(self._retry_history_record)
                row.locate_requested.connect(lambda p: _reveal_file_in_explorer(Path(p)))
                self.history_lay.insertWidget(insert_pos + idx, row)
                self._history_rows.append(row)

            if len(records) > _HISTORY_VISIBLE_LIMIT:
                self.history_cap_lbl.setText(f"展示最近 {_HISTORY_VISIBLE_LIMIT} 条（共保留 {len(records)} 条）")
                self.history_cap_lbl.show()
            else:
                self.history_cap_lbl.hide()
        finally:
            self.history_container.setUpdatesEnabled(True)

    def _refresh_history_ui(self) -> None:
        if self._closed or not shiboken6.isValid(self):
            return
        if self._batch_enqueuing:
            self._history_rows_dirty = True
            return
        self._sync_history_toggle_buttons()
        if self._history_expanded:
            self._rebuild_history_rows()
            self._history_rows_dirty = False
        else:
            self._history_rows_dirty = True
        self._refresh_queue_dock_state()

    def _refresh_queue_dock_state(self) -> None:
        s = self._queue.summary()
        counts = self._history_store.counts()
        has_live = s.total > 0
        has_history = counts["total"] > 0

        if not has_live and not has_history and not self._history_expanded:
            self.queue_dock.hide()
            return

        if has_live or has_history or self._history_expanded:
            self.queue_dock.show()
        self.history_panel.setVisible(self._history_expanded)

        if has_live:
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
        elif has_history:
            parts = []
            if counts["pending"] > 0:
                parts.append(f"待完成 {counts['pending']}")
            if counts["completed"] > 0:
                parts.append(f"已完成 {counts['completed']}")
            if counts["failed"] > 0:
                parts.append(f"失败 {counts['failed']}")
            self.queue_title_lbl.setText(f"下载记录 · {' · '.join(parts)}")
        else:
            self.queue_title_lbl.setText("下载队列与记录")

        if s.active > 0 and s.total_speed_bps > 0:
            self.queue_speed_lbl.setText(MD.format_speed(s.total_speed_bps))
            self.queue_speed_lbl.show()
        else:
            self.queue_speed_lbl.hide()

        running = s.active + s.queued
        failed_total = max(s.failed, counts["failed"])
        completed_total = max(s.done + s.skipped, counts["completed"])
        has_locatable = self._history_store.latest_completed_path() is not None

        self.cancel_all_btn.setVisible(running > 0)
        self.retry_failed_btn.setVisible(failed_total > 0)
        if failed_total > 0:
            self.retry_failed_btn.setText(f"重试失败 ({failed_total})")
        self.clear_completed_btn.setVisible(completed_total > 0)
        self.locate_latest_btn.setVisible(has_locatable)
        self.clear_done_btn.setVisible(running == 0)

        if not has_live:
            self.queue_progress.hide()
        else:
            self.queue_progress.show()
            if running == 0:
                self.queue_progress.setRange(0, 100)
                self.queue_progress.setValue(100)
            elif s.total_bytes_known > 0:
                self.queue_progress.setRange(0, 100)
                pct = max(1, min(99, int(s.total_bytes_done * 100 / s.total_bytes_known)))
                self.queue_progress.setValue(pct)
            else:
                self.queue_progress.setRange(0, 0)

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
        prev_state = prev.state if (prev is not None and prev.task_id == snap_obj.task_id) else ""
        self._track_snapshots[snap_obj.track.track_id] = snap_obj
        row = self._all_track_rows.get(snap_obj.track.track_id) or self._track_rows.get(snap_obj.track.track_id)
        if row is not None and shiboken6.isValid(row):
            row.apply_snapshot(snap_obj)

        # Persist state transitions atomically (avoid rewriting disk on every progress tick)
        is_terminal = snap_obj.state in ("done", "skipped", "failed", "cancelled")
        if is_terminal or (snap_obj.state == "queued" and prev_state != "queued"):
            self._record_history_entry(
                record_id=snap_obj.task_id,
                track=snap_obj.track,
                requested_quality=snap_obj.requested_quality,
                state=snap_obj.state,
                stage_text=snap_obj.stage_text,
                result=snap_obj.result,
            )

    def _on_summary_update(self, summary_obj: object) -> None:
        del summary_obj
        if self._closed or self._batch_enqueuing or not shiboken6.isValid(self):
            return
        self._refresh_queue_dock_state()

    def _sync_terminal_queue_snapshots_to_history(self) -> None:
        lock = getattr(self._queue, "_lock", None)
        records = getattr(self._queue, "_records", None)
        snap_fn = getattr(self._queue, "_snapshot", None)
        if lock is None or not isinstance(records, dict) or not callable(snap_fn):
            return
        with lock:
            snaps = [
                snap_fn(rec)
                for rec in records.values()
                if rec.state in ("done", "skipped", "failed", "cancelled")
            ]
        if not snaps:
            return
        prev_batch = self._batch_enqueuing
        self._batch_enqueuing = True
        try:
            for snap in snaps:
                prev = self._track_snapshots.get(snap.track.track_id)
                if prev is not None and prev.task_id == snap.task_id and prev.state == snap.state:
                    continue
                self._track_snapshots[snap.track.track_id] = snap
                self._record_history_entry(
                    record_id=snap.task_id,
                    track=snap.track,
                    requested_quality=snap.requested_quality,
                    state=snap.state,
                    stage_text=snap.stage_text,
                    result=snap.result,
                )
        finally:
            self._batch_enqueuing = prev_batch

    def closeEvent(self, event) -> None:  # noqa: N802
        self._sync_terminal_queue_snapshots_to_history()
        self._flush_history_save()
        super().closeEvent(event)

    def shutdown(self) -> None:
        self._sync_terminal_queue_snapshots_to_history()
        self._closed = True
        self._flush_history_save()
        self._cancel_search()
        self._queue.shutdown()
        unbind = getattr(self, "_unbind_theme", None)
        if callable(unbind):
            try:
                unbind()
            except Exception:  # noqa: BLE001
                pass
            self._unbind_theme = None


__all__ = [
    "DEFAULT_NAMING_TEMPLATE",
    "MUSIC_NAMING_TEMPLATES",
    "MusicDownloadHistoryStore",
    "MusicHubPage",
    "format_naming_template_preview",
    "normalize_naming_template",
]
