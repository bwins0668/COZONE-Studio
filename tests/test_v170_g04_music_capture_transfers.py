"""COZONE Studio v1.7.0 G04 regression suite:
- MusicHubPage 100-track batch enqueue coalescing (<=2 saves, 0 hidden _HistoryRecordRow builds,
  pre-seeded snapshot dedup, in-place set_platform_filter, setUpdatesEnabled guard).
- music_downloader Windows Defender transient WinError 32/5/EACCES os.replace retry preserving
  FLAC/MP3/LRC tags, 0.25s progress & summary throttle, and MAX_FINISHED_QUEUE_RECORDS=500 cap.
- CapturePage >65536 clipboard skip + 16-byte blake2s digest, single-pass 180ms badge update,
  async FnWorker local duplicate scan & QR decode, and lazy platform chip construction.
- TransfersPage async FnWorker SHA-256/ffmpeg/episode-rename offloading, lock-free 60fps
  _ThemedStudioTaskDelegate.paint (zero Scheduler._lock acquisitions), and (QFont, QFontMetrics) cache.
"""
from __future__ import annotations

import ast
import errno
import hashlib
import os
from pathlib import Path
import re
import struct
import threading
import time
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QMimeData, QObject, QRect, Qt, Signal
from PySide6.QtGui import QColor, QGuiApplication, QImage, QPainter
from PySide6.QtWidgets import QApplication, QStyleOptionViewItem

from cozone.core import archive_extract as AE
from cozone.core import music_downloader as MD
from cozone.core import platforms as PF
from cozone.core import post_process as PP
from cozone.core import settings as S
from cozone.core.free_music_hub import FreeMusicTrack
from cozone.core.models import TaskSpec
from cozone.core.scheduler import DONE, PAUSED, QUEUED, RUNNING, TaskState
from cozone.gui.studio import page_capture as PC
from cozone.gui.studio import page_music as PM
from cozone.gui.studio import page_transfers as PT
from cozone.gui.studio.page_capture import CapturePage
from cozone.gui.studio.page_music import MusicDownloadHistoryStore, MusicHubPage, _AggregateTrackRow, _HistoryRecordRow
from cozone.gui.studio.page_transfers import TransfersPage, _ThemedStudioTaskDelegate
from tests import qt_helpers
from tests.test_v091_copy_guard import tooltip_violations
from tools import privacy_gate

ROOT = Path(__file__).resolve().parents[1]
STUDIO_FILES = (
    ROOT / "cozone" / "gui" / "studio" / "page_music.py",
    ROOT / "cozone" / "gui" / "studio" / "page_capture.py",
    ROOT / "cozone" / "gui" / "studio" / "page_transfers.py",
)
ALL_OWNED_FILES = (
    *STUDIO_FILES,
    ROOT / "cozone" / "core" / "music_downloader.py",
)
_HEX_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b")


@pytest.fixture(scope="module")
def qapp(request) -> QApplication:
    return qt_helpers.qapp(request)


def _flush(app: QApplication, ticks: int = 6) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    for _ in range(ticks):
        app.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def _wait_until(app: QApplication, pred, timeout_s: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        app.processEvents()
        if pred():
            return True
        time.sleep(0.01)
    app.processEvents()
    return bool(pred())


def _make_track(idx: int, source: str = "qq") -> FreeMusicTrack:
    return FreeMusicTrack(
        track_id=f"{source}:{1000 + idx}",
        source=source,
        rid=str(1000 + idx),
        title=f"Track {idx:03d}",
        artist=f"Artist {idx % 7}",
        album="Album G04",
        duration_s=210,
        cover_url="",
        source_label=source.upper(),
        quality_hint="FLAC" if idx % 2 == 0 else "320k",
    )


def _make_minimal_flac(path: Path) -> Path:
    streaminfo = bytes(34)
    hdr = bytes((0x80 | 0x00, 0x00, 0x00, len(streaminfo)))
    audio_payload = b"\xff\xf8\x69\x04\x00\x00\x00\x00" * 64
    path.write_bytes(b"fLaC" + hdr + streaminfo + audio_payload)
    return path


def _make_minimal_mp3(path: Path) -> Path:
    frame = b"\xff\xfb\x90\x00" + (b"\x00" * 413)
    path.write_bytes(frame * 8)
    return path


class _StubHost(QObject):
    tasks_updated = Signal()
    status_changed = Signal()
    bulk_changed = Signal()
    toast_requested = Signal(str)

    def __init__(self, tmp_path: Path, sched=None) -> None:
        super().__init__()
        out_dir = tmp_path / "out"
        out_dir.mkdir(parents=True, exist_ok=True)
        self.s = S.Settings(out_dir=str(out_dir))
        self.s.watch_clipboard = False
        self.toasts: list[str] = []
        self.toast_requested.connect(self.toasts.append)
        if sched is None:
            self._paused_plats: dict[str, str] = {}
            self.sched = SimpleNamespace(
                tasks={},
                order=[],
                paused=False,
                paused_platforms=lambda: dict(self._paused_plats),
                total_speed=lambda: 0.0,
                bulk_batches=lambda: [],
            )
        else:
            self.sched = sched

    def analyse_text(self, raw: str) -> dict:
        urls = [ln.strip() for ln in raw.splitlines() if ln.strip().startswith(("http://", "https://"))]
        cands = [SimpleNamespace(url=u, raw_url=u, platform="sites", kind="single") for u in urls]
        return {
            "count": len(cands),
            "platforms": ["sites"] if cands else [],
            "candidates": cands,
            "needs_netdisk_code": False,
        }

    def admit_text_detailed(self, raw: str, **_kw) -> dict:
        return {"added": 1, "duplicates": 0, "failed": 0, "errors": [], "receipts": []}

    def mark_tasks_dirty(self) -> None:
        return None


# ---------------------------------------------------------------------------
# 0. Hygiene, Tooltip, UTF-8 LF, Bare-Except & Privacy Gate Guards
# ---------------------------------------------------------------------------


def test_g04_static_hygiene_and_privacy_gate() -> None:
    for path in ALL_OWNED_FILES:
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"BOM found in {path.name}"
        assert b"\r" not in raw, f"CRLF found in {path.name}"
        text = raw.decode("utf-8")
        if path in STUDIO_FILES:
            assert _HEX_RE.findall(text) == [], f"Hex literal found in {path.name}: {_HEX_RE.findall(text)}"
            viols = tooltip_violations(path, ast.parse(text, filename=path.name))
            assert viols == [], f"Tooltip > 20 chars in {path.name}: {viols}"

    # TransfersPage must keep zero bare except-pass
    pt_src = (ROOT / "cozone" / "gui" / "studio" / "page_transfers.py").read_text(encoding="utf-8")
    tree = ast.parse(pt_src, filename="page_transfers.py")
    bad_excepts: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ExceptHandler):
            is_broad = node.type is None or (isinstance(node.type, ast.Name) and node.type.id == "Exception")
            is_pass = len(node.body) == 1 and isinstance(node.body[0], ast.Pass)
            if is_broad and is_pass:
                bad_excepts.append(node.lineno)
    assert bad_excepts == [], f"Bare except: pass in page_transfers.py at {bad_excepts}"

    needles = privacy_gate.words()
    for path in (*ALL_OWNED_FILES, Path(__file__).resolve()):
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"BOM found in {path.name}"
        assert b"\r" not in raw, f"CRLF found in {path.name}"
        if needles:
            assert not privacy_gate.hit(path.name.encode("utf-8") + b"\n" + raw, needles), f"privacy_gate hit in {path.name}"


# ---------------------------------------------------------------------------
# 1. MusicHubPage: 100-Track Batch Enqueue Coalescing, Lazy History & In-Place Filter
# ---------------------------------------------------------------------------


def test_music_100_track_batch_enqueue_coalescing_lazy_history_and_inplace_filter(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app_root = tmp_path / "app_cfg"
    app_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(PM, "_cozone_app_dir", lambda: app_root)

    # Pre-seed history file on disk BEFORE __init__ to verify __init__ defers _HistoryRecordRow builds
    pre_store = MusicDownloadHistoryStore(lambda: app_root / "music_download_history.json")
    for i in range(5):
        pre_store.upsert(
            {
                "record_id": f"pre_{i}",
                "track_id": f"qq:pre_{i}",
                "source": "qq",
                "rid": f"pre_{i}",
                "title": f"PreSong {i}",
                "artist": "PreArtist",
                "state": "completed",
            },
            persist=True,
        )

    history_row_inits: list[str] = []
    orig_hist_init = _HistoryRecordRow.__init__

    def _counted_hist_init(self, record, *args, **kwargs):
        history_row_inits.append(str(record.get("record_id") or ""))
        return orig_hist_init(self, record, *args, **kwargs)

    monkeypatch.setattr(_HistoryRecordRow, "__init__", _counted_hist_init)

    save_calls: list[int] = []
    orig_save = MusicDownloadHistoryStore.save

    def _counted_save(self):
        save_calls.append(1)
        return orig_save(self)

    monkeypatch.setattr(MusicDownloadHistoryStore, "save", _counted_save)

    host = _StubHost(tmp_path)
    page = MusicHubPage(host)
    try:
        # 1a. __init__ must construct ZERO hidden _HistoryRecordRow widgets while collapsed
        assert page.is_history_panel_expanded() is False
        assert len(history_row_inits) == 0
        assert len(page._history_rows) == 0
        assert page._history_rows_dirty is True

        # 1b. Populate 100 mixed-platform tracks and verify in-place set_platform_filter
        tracks = [_make_track(i, source="qq" if i % 2 == 0 else "wy") for i in range(100)]
        page._all_tracks = tracks
        page._recompute_source_counts()

        updates_log: list[bool] = []
        orig_set_updates = page.results_container.setUpdatesEnabled

        def _track_updates(enabled: bool) -> None:
            updates_log.append(bool(enabled))
            orig_set_updates(enabled)

        monkeypatch.setattr(page.results_container, "setUpdatesEnabled", _track_updates)
        page._rebuild_visible_rows()
        assert False in updates_log and updates_log[-1] is True

        rows_before = dict(page._track_rows)
        assert len(rows_before) == 100

        track_row_rebuilds: list[str] = []
        orig_track_row_init = _AggregateTrackRow.__init__

        def _counted_track_init(self, *args, **kwargs):
            track_row_rebuilds.append("init")
            return orig_track_row_init(self, *args, **kwargs)

        monkeypatch.setattr(_AggregateTrackRow, "__init__", _counted_track_init)

        page.set_platform_filter("qq")
        assert track_row_rebuilds == [], "set_platform_filter must NOT destroy/recreate _AggregateTrackRow widgets"
        assert set(page._all_track_rows.keys()) == set(rows_before.keys())
        assert len(page._track_rows) == 50
        for tid, row in page._all_track_rows.items():
            assert row is rows_before[tid]
            assert (not row.isHidden()) == tid.startswith("qq:")

        page.set_platform_filter("all")
        assert track_row_rebuilds == []
        assert len(page._track_rows) == 100
        assert all(not r.isHidden() for r in page._all_track_rows.values())

        # 1c. 100-track batch enqueue: stub queue.enqueue to emit initial queued snapshot synchronously
        enqueued_snaps: list[MD.DownloadTaskSnapshot] = []
        record_entry_calls: list[str] = []
        orig_rec_entry = page._record_history_entry

        def _counted_rec_entry(*args, **kwargs):
            record_entry_calls.append(str(kwargs.get("record_id") or ""))
            return orig_rec_entry(*args, **kwargs)

        monkeypatch.setattr(page, "_record_history_entry", _counted_rec_entry)

        def _fake_enqueue(track, **kwargs):
            tid = f"task_{track.track_id}"
            snap = MD.DownloadTaskSnapshot(
                task_id=tid,
                track=track,
                requested_quality=str(kwargs.get("quality") or "lossless"),
                state="queued",
                stage_text="排队中…",
            )
            enqueued_snaps.append(snap)
            return tid

        monkeypatch.setattr(page._queue, "enqueue", _fake_enqueue)

        page._toggle_select_all()
        save_calls.clear()
        history_row_inits.clear()
        page._download_selected_tracks()

        # Simulate initial queued _on_task_update callbacks arriving for all 100 tracks
        for snap in enqueued_snaps:
            page._on_task_update(snap)

        # Pre-seeded _track_snapshots prevents double-accounting in _on_task_update
        assert len(record_entry_calls) == 100, f"Double-accounted tracks: {len(record_entry_calls)}"
        # Zero hidden _HistoryRecordRow builds while panel stays collapsed
        assert len(history_row_inits) == 0
        # Zero synchronous disk writes during tight batch enqueue
        assert len(save_calls) == 0

        # Wait for 250ms coalescing timer to fire -> single disk flush
        assert _wait_until(qapp, lambda: len(save_calls) >= 1, timeout_s=2.0)
        assert len(save_calls) <= 2

        # Expanding history panel builds rows on demand
        page.set_history_panel_expanded(True)
        assert len(history_row_inits) > 0
        assert len(page._history_rows) > 0

        # Mutate history then call closeEvent -> deterministic synchronous flush
        prev_saves = len(save_calls)
        page._record_history_entry(
            record_id="flush_check",
            track=tracks[0],
            requested_quality="lossless",
            state="done",
            stage_text="已完成",
        )
        assert len(save_calls) == prev_saves
        page.close()
        assert len(save_calls) == prev_saves + 1
    finally:
        page.shutdown()
        page.deleteLater()
        _flush(qapp)


# ---------------------------------------------------------------------------
# 2. music_downloader: Transient WinError 32 Retry, 0.25s Throttle & 500 Cap
# ---------------------------------------------------------------------------


def test_music_downloader_replace_retry_preserves_flac_mp3_lrc_tags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr(MD.time, "sleep", sleeps.append)

    real_replace = os.replace
    attempts = {"n": 0}

    def _flaky_replace(src, dst):
        attempts["n"] += 1
        if attempts["n"] <= 3:
            err = PermissionError(errno.EACCES, "Sharing violation", str(dst))
            err.winerror = 32  # type: ignore[attr-defined]
            raise err
        return real_replace(src, dst)

    monkeypatch.setattr(MD.os, "replace", _flaky_replace)

    track = _make_track(1, source="qq")
    flac_path = _make_minimal_flac(tmp_path / "song.flac")
    ok_flac = MD._tag_flac_file(
        flac_path,
        track,
        lyrics_lrc="[00:01.00]Hello FLAC",
        track_number=3,
        date="2026",
    )
    assert ok_flac is True
    assert attempts["n"] == 4
    assert sleeps == [0.005, 0.01, 0.02]
    tags_flac = MD.read_embedded_tags(flac_path)
    assert tags_flac["title"] == track.title
    assert tags_flac["artist"] == track.artist
    assert "Hello FLAC" in tags_flac["lyrics"]

    # MP3 ID3v2.3 tag swap with 4 transient WinError 5 failures
    attempts["n"] = 0
    sleeps.clear()

    def _flaky_replace_5(src, dst):
        attempts["n"] += 1
        if attempts["n"] <= 4:
            err = PermissionError(errno.EACCES, "Access denied", str(dst))
            err.winerror = 5  # type: ignore[attr-defined]
            raise err
        return real_replace(src, dst)

    monkeypatch.setattr(MD.os, "replace", _flaky_replace_5)
    mp3_path = _make_minimal_mp3(tmp_path / "song.mp3")
    ok_mp3 = MD._tag_mp3_file(mp3_path, track, lyrics_lrc="[00:02.00]Hello MP3", track_number=4, date="2026")
    assert ok_mp3 is True
    assert attempts["n"] == 5
    assert sleeps == [0.005, 0.01, 0.02, 0.04]
    tags_mp3 = MD.read_embedded_tags(mp3_path)
    assert tags_mp3["title"] == track.title
    assert "Hello MP3" in tags_mp3["lyrics"]

    # Non-transient ENOSPC must raise immediately with zero retries
    sleeps.clear()

    def _enospc_replace(_src, _dst):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(MD.os, "replace", _enospc_replace)
    with pytest.raises(OSError) as exc_info:
        MD._replace_with_retry(tmp_path / "a", tmp_path / "b")
    assert exc_info.value.errno == errno.ENOSPC
    assert sleeps == []


def test_aggregate_download_queue_progress_throttle_and_500_record_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    task_snaps: list[MD.DownloadTaskSnapshot] = []
    summary_snaps: list[MD.QueueSummary] = []

    fake_clock = [100.0]
    monkeypatch.setattr(MD.time, "monotonic", lambda: fake_clock[0])

    def _fake_download(track, *, on_progress=None, on_stage=None, **_kwargs):
        if callable(on_stage):
            on_stage("正在下载…")
        if callable(on_progress):
            # 30 rapid ticks at same 10% within 0.1s -> must be throttled
            for i in range(30):
                fake_clock[0] += 0.003
                on_progress(1000 + i, 10000, 500_000.0)
            # Advance >= 0.25s at same 10% -> must emit once
            fake_clock[0] += 0.26
            on_progress(1040, 10000, 520_000.0)
            # Change integer percent to 25% immediately -> must emit immediately
            fake_clock[0] += 0.005
            on_progress(2500, 10000, 600_000.0)
        return MD.MusicDownloadResult(
            ok=True,
            source="aggregate",
            title=track.title,
            dest_dir=tmp_path,
            requested_quality="lossless",
            actual_quality="lossless",
            saved_paths=(tmp_path / f"{track.rid}.flac",),
            total_bytes=10000,
        )

    monkeypatch.setattr(MD, "download_aggregated_track", _fake_download)

    q = MD.AggregateDownloadQueue(
        max_workers=1,
        on_task_update=task_snaps.append,
        on_summary_update=summary_snaps.append,
    )
    try:
        tr = _make_track(1, source="qq")
        q.enqueue(tr, dest_dir=tmp_path)
        deadline = time.time() + 4.0
        while time.time() < deadline:
            if any(s.state == "done" for s in task_snaps):
                break
            time.sleep(0.01)

        dl_snaps = [s for s in task_snaps if s.state == "downloading"]
        # 1 from _on_stage("正在下载…") + 1 from first 10% pct change + 1 from >=0.25s + 1 from 25% pct change
        assert len(dl_snaps) <= 4, f"Expected <=4 throttled downloading snapshots, got {len(dl_snaps)}"
        assert any(s.state == "done" for s in task_snaps)

        # Verify summary() rescan caching within 0.25s when no state mutated
        s1 = q.summary()
        fake_clock[0] += 0.05
        s2 = q.summary()
        assert s2 is s1

        # Verify MAX_FINISHED_QUEUE_RECORDS = 500 pruning cap
        assert MD.MAX_FINISHED_QUEUE_RECORDS == 500
        with q._lock:
            for i in range(560):
                tid = f"done_{i}"
                q._records[tid] = MD._QueueRecord(
                    task_id=tid,
                    track=_make_track(i + 10, source="qq"),
                    requested_quality="lossless",
                    dest_dir=tmp_path,
                    skip_existing=True,
                    organize_by_artist=False,
                    embed_metadata=True,
                    fetch_cover=True,
                    state="done" if i % 2 == 0 else "failed",
                    finished_ts=float(i + 1),
                )
            # Also add 2 active tasks that must NEVER be pruned
            for j in range(2):
                aid = f"active_{j}"
                q._records[aid] = MD._QueueRecord(
                    task_id=aid,
                    track=_make_track(9000 + j, source="wy"),
                    requested_quality="lossless",
                    dest_dir=tmp_path,
                    skip_existing=True,
                    organize_by_artist=False,
                    embed_metadata=True,
                    fetch_cover=True,
                    state="downloading",
                )
            pruned = q._prune_finished_records_locked()
            assert pruned >= 60
            terminal_left = [r for r in q._records.values() if r.state in ("done", "skipped", "failed", "cancelled")]
            active_left = [r for r in q._records.values() if r.state == "downloading"]
            assert len(terminal_left) == MD.MAX_FINISHED_QUEUE_RECORDS
            assert len(active_left) == 2
    finally:
        q.shutdown()


# ---------------------------------------------------------------------------
# 3. CapturePage: Giant Clipboard, 16-Byte Blake2s, 180ms Single Pass, Async FnWorkers & Lazy Chips
# ---------------------------------------------------------------------------


def test_capture_page_clipboard_guard_single_pass_async_workers_and_lazy_chips(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = _StubHost(tmp_path)
    page = CapturePage(host)
    main_tid = threading.get_ident()
    try:
        # 3a. Lazy collapsed platform chips: 0 built at __init__, all built on first expand
        assert page._plat_chips_built is False
        assert len(page._plat_chips) == 0
        assert page.plats_collapsible.is_expanded is False
        page.toggle_plats_btn.click()
        _flush(qapp)
        assert page._plat_chips_built is True
        assert len(page._plat_chips) == len(PF.REGISTRY) >= 36

        # 3b. Clipboard guard: skip non-text & >65536 chars; store only 16-byte blake2s digest
        page.clip_watch_cb.setChecked(True)
        extract_calls: list[int] = []
        orig_extract = PC.extract_smart_paste_links

        def _counted_extract(txt: str):
            extract_calls.append(len(txt))
            return orig_extract(txt)

        monkeypatch.setattr(PC, "extract_smart_paste_links", _counted_extract)

        class _FakeClip:
            def __init__(self, md: QMimeData):
                self._md = md

            def mimeData(self):  # noqa: N802
                return self._md

        # Non-text clipboard (image only) -> skipped
        md_img = QMimeData()
        md_img.setImageData(QImage(8, 8, QImage.Format.Format_ARGB32))
        monkeypatch.setattr(QGuiApplication, "clipboard", staticmethod(lambda: _FakeClip(md_img)))
        page._on_clipboard_changed()
        assert extract_calls == []

        # Giant >65_536 text -> skipped without parsing or storing in RAM
        giant_txt = "https://pan.baidu.com/s/1AbCdEfG " + ("x" * 70_000)
        md_giant = QMimeData()
        md_giant.setText(giant_txt)
        monkeypatch.setattr(QGuiApplication, "clipboard", staticmethod(lambda: _FakeClip(md_giant)))
        page._on_clipboard_changed()
        assert extract_calls == []
        assert page._last_clip == b""

        # Normal text -> stored as 16-byte blake2s digest only
        norm_txt = "https://pan.baidu.com/s/1NormalShare123 提取码: ab12"
        md_norm = QMimeData()
        md_norm.setText(norm_txt)
        monkeypatch.setattr(QGuiApplication, "clipboard", staticmethod(lambda: _FakeClip(md_norm)))
        page._on_clipboard_changed()
        expected_digest = hashlib.blake2s(norm_txt.strip().encode("utf-8"), digest_size=16).digest()
        assert isinstance(page._last_clip, bytes)
        assert len(page._last_clip) == 16
        assert page._last_clip == expected_digest
        assert len(extract_calls) == 1

        # 3c. Per-keystroke textChanged must NOT synchronously invoke _update_line_count_badge
        badge_calls: list[int] = []
        orig_badge = page._update_line_count_badge

        def _counted_badge(*args, **kwargs):
            badge_calls.append(1)
            return orig_badge(*args, **kwargs)

        monkeypatch.setattr(page, "_update_line_count_badge", _counted_badge)
        page.link_edit.setPlainText("https://example.org/file1.mkv")
        page.link_edit.setPlainText("https://example.org/file1.mkv\nhttps://example.org/file2.mkv")
        assert badge_calls == [], "Keystrokes must not synchronously parse/update badge before 180ms timer"
        assert _wait_until(qapp, lambda: len(badge_calls) == 1, timeout_s=2.0)

        # 3d. Async FnWorker local duplicate scan off GUI thread
        dup_worker_tids: list[int] = []

        def _fake_find_dups(folder: str, fnames):
            dup_worker_tids.append(threading.get_ident())
            return [Path(folder) / "movie.mkv"]

        monkeypatch.setattr(AE, "find_local_duplicates", _fake_find_dups)
        cand = SimpleNamespace(url="https://cdn.example.org/movie.mkv", raw_url="https://cdn.example.org/movie.mkv", platform="sites", kind="single")
        page._refresh_preadmit_health([cand])
        assert _wait_until(qapp, lambda: bool(dup_worker_tids) and not page.preadmit_badge.isHidden(), timeout_s=3.0)
        assert dup_worker_tids[0] != main_tid, "find_local_duplicates must run off the GUI thread"
        assert "目录同名" in page.preadmit_badge.text()

        # 3e. Async FnWorker QR decode (dropped image & dropped image files) off GUI thread
        qr_img_tids: list[int] = []
        qr_file_tids: list[int] = []

        def _fake_decode_img(_img):
            qr_img_tids.append(threading.get_ident())
            return ("https://pan.quark.cn/s/qrImgAsync1",)

        def _fake_decode_files(_paths):
            qr_file_tids.append(threading.get_ident())
            return ("https://pan.quark.cn/s/qrFileAsync2",)

        monkeypatch.setattr(PC, "decode_qr_image", _fake_decode_img)
        monkeypatch.setattr(PC, "extract_qr_payloads_from_files", _fake_decode_files)

        img = QImage(32, 32, QImage.Format.Format_ARGB32)
        img.fill(QColor(255, 255, 255))
        page.handle_dropped_image(img)
        assert _wait_until(qapp, lambda: "qrImgAsync1" in page.link_edit.toPlainText(), timeout_s=3.0)
        assert qr_img_tids and qr_img_tids[0] != main_tid

        png_path = tmp_path / "qr.png"
        assert img.save(str(png_path), "PNG")
        page.handle_dropped_files([str(png_path)])
        assert _wait_until(qapp, lambda: "qrFileAsync2" in page.link_edit.toPlainText(), timeout_s=3.0)
        assert qr_file_tids and qr_file_tids[0] != main_tid
    finally:
        page.shutdown()
        page.deleteLater()
        _flush(qapp)


# ---------------------------------------------------------------------------
# 4. TransfersPage: Async FnWorker SHA-256/FFmpeg/Rename & Lock-Free 60fps Paint
# ---------------------------------------------------------------------------


def test_transfers_page_async_inspector_workers_and_lock_free_60fps_paint(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock_acquires: list[int] = []
    paused_calls: list[int] = []

    class _TrackedLock:
        def __init__(self) -> None:
            self._inner = threading.RLock()

        def __enter__(self):
            lock_acquires.append(1)
            return self._inner.__enter__()

        def __exit__(self, *args):
            return self._inner.__exit__(*args)

    class _TrackedSched:
        def __init__(self) -> None:
            self._lock = _TrackedLock()
            self.tasks: dict[str, TaskState] = {}
            self.order: list[str] = []
            self.paused = False
            self._paused_plats: dict[str, str] = {"baidu": "user"}

        def paused_platforms(self) -> dict[str, str]:
            with self._lock:
                paused_calls.append(1)
                return dict(self._paused_plats)

        def total_speed(self) -> float:
            return 0.0

        def bulk_batches(self) -> list:
            return []

    sched = _TrackedSched()
    st_queued = TaskState(
        spec=TaskSpec(id="t_baidu", url="https://pan.baidu.com/s/1PausedDemo", platform="baidu", kind="single", out_dir=str(tmp_path)),
        status=QUEUED,
        cur_name="Demo.mkv",
    )
    st_running = TaskState(
        spec=TaskSpec(id="t_run", url="https://www.bilibili.com/video/BV1GJ411x7h7", platform="bilibili", kind="video", out_dir=str(tmp_path)),
        status=RUNNING,
        cur_name="Running.mp4",
        speed=2_500_000,
        cur_done=50_000_000,
        cur_total=100_000_000,
    )
    sched.tasks = {st_queued.id: st_queued, st_running.id: st_running}
    sched.order = [st_queued.id, st_running.id]

    host = _StubHost(tmp_path, sched=sched)
    page = TransfersPage(host)
    main_tid = threading.get_ident()
    try:
        # 4a. Lock-free 60fps paint: snapshot populated on refresh, ZERO lock acquires during paint
        assert page._paused_platforms_snap == frozenset({"baidu"})
        assert page.delegate._paused_platforms_snap == frozenset({"baidu"})

        lock_acquires.clear()
        paused_calls.clear()

        img = QImage(780, 180, QImage.Format.Format_ARGB32)
        painter = QPainter(img)
        try:
            opt = QStyleOptionViewItem()
            opt.rect = QRect(0, 0, 760, 76)
            opt.font = page.font()
            for _frame in range(10):
                for row in range(page.model.rowCount()):
                    idx = page.model.index(row, 0)
                    page.delegate.paint(painter, opt, idx)
        finally:
            painter.end()

        assert lock_acquires == [], f"Scheduler._lock must NEVER be acquired during paint, got {len(lock_acquires)}"
        assert paused_calls == [], f"paused_platforms() must NEVER be called during paint, got {len(paused_calls)}"
        # Derived (QFont, QFontMetrics) cache populated and bounded across 10 frames x 2 rows
        assert len(page.delegate._font_cache) > 0
        cache_size_after_warmup = len(page.delegate._font_cache)
        painter2 = QPainter(img)
        try:
            for row in range(page.model.rowCount()):
                page.delegate.paint(painter2, opt, page.model.index(row, 0))
        finally:
            painter2.end()
        assert len(page.delegate._font_cache) == cache_size_after_warmup

        # 4b. Async FnWorker SHA-256, FFmpeg remux, extract audio, tag audio, and plan_episode_renames
        worker_tids: dict[str, int] = {}
        sample_file = tmp_path / "sample.mkv"
        sample_file.write_bytes(b"cozone-v170-g04-payload")
        expected_sha = hashlib.sha256(b"cozone-v170-g04-payload").hexdigest()

        orig_sha = PP.compute_file_sha256

        def _tracked_sha(p):
            worker_tids["sha256"] = threading.get_ident()
            return orig_sha(p)

        def _tracked_remux(p, **_kw):
            worker_tids["remux"] = threading.get_ident()
            out = Path(p).with_suffix(".mp4")
            out.write_bytes(b"mp4")
            return out

        def _tracked_extract(p, **_kw):
            worker_tids["extract"] = threading.get_ident()
            out = Path(p).with_suffix(".mp3")
            out.write_bytes(b"mp3")
            return out

        def _tracked_tag(p, **_kw):
            worker_tids["tag"] = threading.get_ident()
            return Path(p)

        def _tracked_plan(_folder):
            worker_tids["plan"] = threading.get_ident()
            return [(tmp_path / "ep1.mkv", tmp_path / "S01E01.mkv"), (tmp_path / "ep2.mkv", tmp_path / "S01E02.mkv")]

        monkeypatch.setattr(PP, "compute_file_sha256", _tracked_sha)
        monkeypatch.setattr(PP, "remux_to_mp4", _tracked_remux)
        monkeypatch.setattr(PP, "extract_audio_track", _tracked_extract)
        monkeypatch.setattr(PP, "embed_audio_metadata", _tracked_tag)
        monkeypatch.setattr(PP, "plan_episode_renames", _tracked_plan)
        monkeypatch.setattr(PT.QDesktopServices, "openUrl", lambda _u: True)
        monkeypatch.setattr(PT, "studio_prompt", lambda *_a, **_k: ("TestTitle", True))
        monkeypatch.setattr(PT, "studio_confirm", lambda *_a, **_k: False)

        page._compute_sha256_file(sample_file)
        assert any("正在后台计算 SHA-256" in t for t in host.toasts)
        assert _wait_until(qapp, lambda: any(expected_sha[:16] in t for t in host.toasts), timeout_s=3.0)
        assert worker_tids["sha256"] != main_tid

        page._ffmpeg_remux(sample_file)
        assert _wait_until(qapp, lambda: any("已完成无损 MP4 封装" in t for t in host.toasts), timeout_s=3.0)
        assert worker_tids["remux"] != main_tid

        page._ffmpeg_extract_audio(sample_file)
        assert _wait_until(qapp, lambda: any("已提取音轨" in t for t in host.toasts), timeout_s=3.0)
        assert worker_tids["extract"] != main_tid

        page._ffmpeg_tag_audio(sample_file, st_running)
        assert _wait_until(qapp, lambda: any("已写入元信息标签" in t for t in host.toasts), timeout_s=3.0)
        assert worker_tids["tag"] != main_tid

        page._preview_episode_rename(str(tmp_path))
        assert _wait_until(qapp, lambda: "plan" in worker_tids and not page._inspector_workers, timeout_s=3.0)
        assert worker_tids["plan"] != main_tid
    finally:
        page.shutdown()
        page.deleteLater()
        _flush(qapp)
