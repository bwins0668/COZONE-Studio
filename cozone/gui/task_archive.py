"""Task archive: finished tasks leave tasks.json for an append-only jsonl, plus the 查看归档 dialog.

Split out of ``gui/main_window.py`` (which re-exports the public names): pure file helpers
(``archive_file`` / ``append_archive`` / ``tail_lines`` / ``read_archive``), the snapshot partition
``archive_split`` (no Qt, unit-testable) and :class:`ArchiveDialog`.

v0.14: 平台 names every platform (「BT / 磁力」, YouTube) in its colour, like the task table; a magnet link is copied,
never opened (that would start another BT program).
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

from PySide6.QtCore import QUrl, Qt
from PySide6.QtGui import QDesktopServices, QGuiApplication, QKeySequence, QPalette, QShortcut
from PySide6.QtWidgets import (QAbstractItemView, QDialog, QDialogButtonBox, QHBoxLayout, QHeaderView, QLabel,
                               QLineEdit, QMenu, QMessageBox, QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout)

from . import guards, icons
from ..core.models import LONG_PLATFORMS, PLATFORM_LABELS, Platform
from ..core.scheduler import (DONE, FAILED, FINISHED_STATUSES, NEED_LOGIN, NEED_VERIFY, PAUSED, PRIORITY_NORMAL, QUEUED,
                              RUNNING, STATUS_LABELS)
from ..core.settings import PLATFORMS, tasks_file
from ..core.task_state import priority_tier

MAX_SAVED_TASKS = 2000            # hard cap of tasks.json entries (surplus is archived); Settings.archive_keep is the user-facing one
# v0.11: a subscription automatic update that found nothing new and failed nothing is archived this long after it
# ended, once no automatic task is queued or running (one batch at a time) - or at once when the same link has
# a newer task (the next batch); manual tasks never take this path
AUTO_IDLE_KEEP_S = 3600
# task archive: finished entries leave tasks.json for an append-only jsonl (one task per line) once they are
# older than ``archive_days`` or beyond the newest ``archive_keep`` finished entries (Settings fields read
# with getattr so the GUI works until the settings dialog grows the two spin boxes)
ARCHIVE_FILE = "tasks_archive.jsonl"
ARCHIVE_DAYS_DEFAULT = 30
ARCHIVE_KEEP_DEFAULT = 2000
ARCHIVE_READ_LINES = 5000         # the 查看归档 dialog reads at most this many (newest) lines


def archive_file() -> Path:
    """``%APPDATA%\\COZONE\\tasks_archive.jsonl`` (next to tasks.json; never read by the task table)."""
    return tasks_file().with_name(ARCHIVE_FILE)


def archive_task_id(d: dict) -> str:
    """Canonical task ID of a task snapshot / archive entry (``''`` if absent)."""
    if not isinstance(d, dict):
        return ""
    raw_spec = d.get("spec")
    spec = raw_spec if isinstance(raw_spec, dict) else {}
    return str(spec.get("id") or d.get("id") or "").strip()


def archived_task_ids(path: Path | None = None, *, strict: bool = False) -> set[str]:
    """Return all non-empty task IDs persisted in the archive JSONL without altering disk history."""
    target = archive_file() if path is None else Path(path)
    if not target.is_file():
        return set()
    ids: set[str] = set()
    try:
        with target.open("rb") as fh:
            for raw in fh:
                s = raw.strip()
                if not s:
                    continue
                try:
                    d = json.loads(s.decode("utf-8", "replace"))
                except ValueError:
                    continue
                tid = archive_task_id(d)
                if tid:
                    ids.add(tid)
    except OSError:
        if strict:
            raise
        return set()
    return ids


def append_archive(records: list[dict], now: float | None = None) -> int:
    """Append task dicts (``TaskState.to_dict``) to the archive, one JSON object per line, each stamped with
    ``archived_at`` and deduplicated idempotently by task ID.  Returns how many input records are confirmed
    persisted in the archive (0 on failure); never raises (bookkeeping must not break the UI)."""
    if not records:
        return 0
    now = time.time() if now is None else now
    try:
        # Serialize every record before touching the file: a bad record must not leave half a batch behind.
        serialized: list[tuple[str, str]] = []
        for d in records:
            if not isinstance(d, dict):
                raise TypeError("archive record must be a dict")
            line = json.dumps(dict(d, archived_at=now), ensure_ascii=False) + "\n"
            serialized.append((archive_task_id(d), line))

        f = archive_file()
        f.parent.mkdir(parents=True, exist_ok=True)
        seen_ids = archived_task_ids(f, strict=True)
        new_lines: list[str] = []
        for tid, line in serialized:
            if tid:
                if tid in seen_ids:
                    continue
                seen_ids.add(tid)
            new_lines.append(line)

        if new_lines:
            payload = "".join(new_lines).encode("utf-8")
            with f.open("a+b") as fh:
                start = fh.tell()
                try:
                    if fh.write(payload) != len(payload):
                        raise OSError("任务归档写入不完整")
                    fh.flush()
                    os.fsync(fh.fileno())
                except Exception:
                    # The caller keeps the original task records when this fails; remove any
                    # partial suffix so its next attempt cannot create a corrupt JSONL line.
                    fh.seek(start)
                    fh.truncate()
                    fh.flush()
                    raise
        return len(records)
    except Exception:  # noqa: BLE001
        return 0


def tail_lines(path: Path, n: int) -> list[str]:
    """The last ``n`` lines of a text file without reading all of it (blocks from the end)."""
    try:
        size = path.stat().st_size
    except OSError:
        return []
    chunks: list[bytes] = []
    newlines = 0
    with path.open("rb") as fh:
        pos = size
        while pos > 0 and newlines <= n:
            step = min(65536, pos)
            pos -= step
            fh.seek(pos)
            block = fh.read(step)
            chunks.append(block)
            newlines += block.count(b"\n")
    data = b"".join(reversed(chunks)).decode("utf-8", "replace")
    lines = [ln for ln in data.splitlines() if ln.strip()]
    return lines[-n:]


def read_archive(n: int = ARCHIVE_READ_LINES) -> list[dict]:
    """The newest ``n`` archived tasks, newest first; unparsable lines are skipped.
    Deduplicates by non-empty task ID (keeping the newest record) without modifying historical files."""
    raw_out: list[dict] = []
    for ln in tail_lines(archive_file(), n):
        try:
            d = json.loads(ln)
        except ValueError:
            continue
        if isinstance(d, dict) and isinstance(d.get("spec"), dict):
            raw_out.append(d)
    raw_out.reverse()
    out: list[dict] = []
    seen_ids: set[str] = set()
    for d in raw_out:
        tid = archive_task_id(d)
        if tid:
            if tid in seen_ids:
                continue
            seen_ids.add(tid)
        out.append(d)
    return out


def archive_record_key(d: dict) -> str:
    """Stable identifier for one archived task JSONL entry."""
    if not isinstance(d, dict):
        return ""
    spec = d.get("spec") if isinstance(d.get("spec"), dict) else {}
    tid = str(d.get("id") or spec.get("id") or "")
    arch_at = str(d.get("archived_at") or "")
    ended = str(d.get("ended") or "")
    url = str(spec.get("url") or "")
    return f"{tid}|{arch_at}|{ended}|{url}"


def delete_archive_entries(keys) -> int:
    """Remove archived task records matching any key in ``keys`` atomically. Returns deleted count."""
    targets = {str(k) for k in (keys or ()) if str(k)}
    if not targets:
        return 0
    f = archive_file()
    if not f.is_file():
        return 0
    try:
        raw_lines = f.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return 0
    kept: list[str] = []
    removed = 0
    for ln in raw_lines:
        s = ln.strip()
        if not s:
            continue
        try:
            d = json.loads(s)
        except ValueError:
            kept.append(ln)
            continue
        if isinstance(d, dict) and isinstance(d.get("spec"), dict) and archive_record_key(d) in targets:
            removed += 1
            continue
        kept.append(ln)
    if removed <= 0:
        return 0
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        tmp = f.with_suffix(".jsonl.tmp")
        tmp.write_text(("\n".join(kept) + "\n") if kept else "", encoding="utf-8")
        os.replace(tmp, f)
        return removed
    except OSError:
        return 0


def clear_archive() -> int:
    """Delete all valid archived task entries cleanly. Returns count cleared."""
    n = len(read_archive(ARCHIVE_READ_LINES))
    f = archive_file()
    if not f.is_file():
        return 0
    try:
        tmp = f.with_suffix(".jsonl.tmp")
        tmp.write_text("", encoding="utf-8")
        os.replace(tmp, f)
        return n
    except OSError:
        return 0


def is_auto(d: dict) -> bool:
    """A snapshot entry of a subscription *automatic* update (v0.16: the 'auto' priority tier - a bulk import row
    is not one)."""
    try:
        return priority_tier(d.get("priority", PRIORITY_NORMAL)) == "auto"
    except AttributeError:
        return False


def needs_action(d: dict) -> bool:
    """需要处理 (core.task_display.needs_action) of a snapshot entry: failed, waiting for a login / a verification,
    incomplete or with failed files - v0.16: the age rule of :func:`archive_split` leaves it in the list."""
    status = d.get("status")
    if status in (FAILED, NEED_LOGIN, NEED_VERIFY):
        return True
    if status != DONE:
        return False
    try:
        fail = int(d.get("fail") or 0)
    except (TypeError, ValueError):
        fail = 0
    return bool(d.get("incomplete")) or fail > 0 or d.get("error_kind") in (NEED_LOGIN, NEED_VERIFY)


def is_idle_auto(d: dict) -> bool:
    """An automatic update that ended with nothing new and nothing failed (and no incomplete listing / error)."""
    try:
        return (is_auto(d) and d.get("status") == DONE and not int(d.get("ok") or 0) and not int(d.get("fail") or 0)
                and not d.get("incomplete") and not d.get("error_kind"))
    except (TypeError, ValueError):
        return False


def archive_split(snap: list[dict], days: int, keep_n: int, now: float | None = None,
                  protect=()) -> tuple[list[dict], list[dict]]:
    """Partition a scheduler snapshot into (keep in tasks.json, move to the archive).

    Unfinished tasks (queued / running / paused) are never archived.  Finished ones (完成 / 取消 / 失败)
    go once they are older than ``archive_days`` (v0.16: not those that need a look - 失败, 不完整, 部分失败, a login
    problem: :func:`needs_action`); every settled task (incl. 需要登录) beyond the newest
    ``archive_keep`` (and the hard ``MAX_SAVED_TASKS`` cap) goes too.  ``days`` / ``keep_n`` are the two
    Settings limits (``MainWindow._archive_limits``); 0 disables the respective rule.

    v0.11: the count limit archives subscription *automatic* updates first (oldest first) and manual tasks only
    when the automatic ones alone do not make room, so a few hundred subscriptions no longer push the user's own
    tasks out within days.  An automatic update with 「新下载 0、无失败」 (:func:`is_idle_auto`) does not stay
    either: it goes once a newer task of the same link exists (the next batch), or ``AUTO_IDLE_KEEP_S`` after it
    ended when no automatic task is queued or running.

    ``protect`` (task ids): settled tasks the count limit leaves alone -- the automatic batch that is still running
    and the 需要验证 tasks of a held platform (``MainWindow._archive_protected``).  They do not count against
    ``keep_n``; the hard ``MAX_SAVED_TASKS`` cap still applies (the others make room first)."""
    now = time.time() if now is None else now
    protect = set(protect or ())
    live = [d for d in snap if d.get("status") in (QUEUED, RUNNING, PAUSED)]
    settled = [d for d in snap if d.get("status") not in (QUEUED, RUNNING, PAUSED)]

    def when(d: dict) -> float:
        try:
            return float(d.get("ended") or d.get("started") or 0.0)
        except (TypeError, ValueError):
            return 0.0

    def url(d: dict) -> str:
        spec = d.get("spec")
        return str(spec.get("url") or "") if isinstance(spec, dict) else ""

    def tid(d: dict) -> str:
        spec = d.get("spec")
        return str(spec.get("id") or "") if isinstance(spec, dict) else ""

    pos = {id(d): k for k, d in enumerate(snap)}             # list position breaks ties (later = newer)
    settled.sort(key=lambda d: (when(d), pos[id(d)]), reverse=True)        # newest first
    # manual first (kept first), then automatic: each newest first
    ranked = [d for d in settled if not is_auto(d)] + [d for d in settled if is_auto(d)]
    room = max(0, MAX_SAVED_TASKS - len(live))
    shielded = [d for d in ranked if tid(d) in protect][:room]
    shielded_ids = set(map(id, shielded))
    # the others share what the protected ones leave of the hard cap; the user's keep_n is not reduced by them
    room_rest = max(0, room - len(shielded))
    limit = min(keep_n, room_rest) if keep_n > 0 else room_rest
    cutoff = now - days * 86400 if days > 0 else None
    auto_busy = any(is_auto(d) and d.get("status") in (QUEUED, RUNNING) for d in live)
    live_ids = set(map(id, live))
    newest_of: dict[str, tuple] = {}                          # url -> (unfinished?, ended, position) of its newest
    for d in snap:
        u = url(d)
        if u:
            key = (id(d) in live_ids, when(d), pos[id(d)])
            if u not in newest_of or key > newest_of[u]:
                newest_of[u] = key
    archive: list[dict] = []
    k = 0                                                     # rank among the entries the count limit applies to
    for d in ranked:
        t = when(d)
        old = (cutoff is not None and t > 0 and t < cutoff and d.get("status") in FINISHED_STATUSES
               and not needs_action(d))
        idle = False
        if is_idle_auto(d):
            mine = (False, t, pos[id(d)])
            superseded = bool(url(d)) and newest_of.get(url(d), mine) > mine
            idle = superseded or (not auto_busy and t > 0 and now - t >= AUTO_IDLE_KEEP_S)
        if id(d) in shielded_ids:
            over = False
        else:
            over = k >= limit
            k += 1
        if over or old or idle:
            archive.append(d)
    gone = set(map(id, archive))
    keep = [d for d in snap if id(d) not in gone]
    archive.sort(key=lambda d: (when(d), pos[id(d)]), reverse=True)       # newest first, as before
    return keep, archive


class ArchiveDialog(QDialog):
    """查看归档: read-only list of the archived tasks (tasks_archive.jsonl, newest ``ARCHIVE_READ_LINES`` lines)
    with a search box.  Non-modal; the file is read when the dialog opens / 刷新 is clicked, never on a timer."""

    COLUMNS = ["日期", "平台", "链接", "状态", "文件"]

    def __init__(self, parent=None, limit: int = ARCHIVE_READ_LINES):
        super().__init__(parent)
        self.setWindowTitle("任务归档")
        self.setModal(False)
        self.resize(900, 520)
        self.limit = int(limit)
        self.records: list[dict] = []
        lay = QVBoxLayout(self)
        top = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setAccessibleName("按链接、平台、状态或日期搜索归档")
        self.search.addAction(icons.icon("search", role="muted"), QLineEdit.LeadingPosition)
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self._apply_filter)
        top.addWidget(self.search, 1)
        self.refresh_btn = QPushButton("刷新")
        self.refresh_btn.clicked.connect(self.refresh)
        top.addWidget(self.refresh_btn)
        self.open_btn = QPushButton("打开归档文件夹")
        self.open_btn.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(archive_file().parent))))
        top.addWidget(self.open_btn)
        self.delete_btn = QPushButton("删除所选")
        self.delete_btn.clicked.connect(self.delete_selected)
        top.addWidget(self.delete_btn)
        self.clear_btn = QPushButton("清空归档")
        self.clear_btn.clicked.connect(self.clear_all)
        top.addWidget(self.clear_btn)
        lay.addLayout(top)
        self.table = QTableWidget(0, len(self.COLUMNS))
        self.table.setHorizontalHeaderLabels(self.COLUMNS)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.table.setAlternatingRowColors(True)
        self.table.setWordWrap(False)
        self.table.verticalHeader().setVisible(False)
        h = self.table.horizontalHeader()
        for c, w in enumerate((130, 90, 380, 80)):
            h.resizeSection(c, w)
        h.setSectionResizeMode(len(self.COLUMNS) - 1, QHeaderView.Stretch)
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._context_menu)
        QShortcut(QKeySequence(Qt.Key_Delete), self.table, self.delete_selected, context=Qt.WidgetShortcut)
        lay.addWidget(self.table, 1)
        self.count = QLabel("")
        self.count.setForegroundRole(QPalette.PlaceholderText)
        box = QDialogButtonBox(QDialogButtonBox.Close)
        box.rejected.connect(self.reject)
        bottom = QHBoxLayout()
        bottom.addWidget(self.count, 1)
        bottom.addWidget(box)
        lay.addLayout(bottom)
        guards.settle_default(self)           # v0.16: Enter in the search box presses no button (刷新 was the default)
        self.refresh()

    # ------------------------------------------------------------ data
    @staticmethod
    def _row_text(d: dict) -> tuple[str, str, str, str, str]:
        spec = d.get("spec") or {}
        try:
            t = float(d.get("ended") or d.get("started") or d.get("archived_at") or 0.0)
        except (TypeError, ValueError):
            t = 0.0
        date = time.strftime("%Y-%m-%d %H:%M", time.localtime(t)) if t > 0 else ""
        p = str(spec.get("platform") or "")
        platform = PLATFORM_LABELS.get(Platform(p), p) if p in PLATFORMS or p in LONG_PLATFORMS else p
        status = STATUS_LABELS.get(str(d.get("status") or ""), str(d.get("status") or ""))
        ok, skip, fail = (int(d.get(k) or 0) for k in ("ok", "skip", "fail"))
        files = f"新 {ok} / 已存在 {skip}" + (f" / 失败 {fail}" if fail else "")
        url = str(spec.get("url") or "")
        if p in LONG_PLATFORMS:                 # (a magnet's dn: direction overrides and the like shown as �)
            from .bt_files_dialog import display_name

            url = display_name(url)
        return date, platform, url, status, files

    def refresh(self) -> None:
        self.records = read_archive(self.limit)
        self.table.setRowCount(0)
        self.table.setRowCount(len(self.records))
        from .theme import mark_icon, token

        for r, d in enumerate(self.records):
            cells = self._row_text(d)
            for c, text in enumerate(cells):
                it = QTableWidgetItem(text)
                if c == 1:                    # (v0.14: the platform's colour, as in the task table)
                    key = str((d.get("spec") or {}).get("platform") or "")
                    it.setIcon(mark_icon(key))
                    it.setForeground(token("text"))
                if c == 2:
                    it.setToolTip(text)
                if c == 4 and d.get("message"):
                    it.setToolTip(str(d.get("message")))
                self.table.setItem(r, c, it)
        self._apply_filter()

    def _apply_filter(self, *_):
        needle = self.search.text().strip().lower()
        shown = 0
        for r, d in enumerate(self.records):
            hay = " ".join(self._row_text(d)).lower() + " " + str(d.get("message") or "").lower()
            hide = bool(needle) and needle not in hay
            self.table.setRowHidden(r, hide)
            shown += 0 if hide else 1
        total = len(self.records)
        more = f"（只显示最近 {self.limit} 条）" if total >= self.limit else ""
        self.count.setText((f"显示 {shown} / {total} 条" if needle else f"共 {total} 条归档任务") + more)

    def visible_rows(self) -> list[int]:
        return [r for r in range(self.table.rowCount()) if not self.table.isRowHidden(r)]

    def _context_menu(self, pos):
        row = self.table.rowAt(pos.y())
        if row < 0 or row >= len(self.records):
            return
        d = self.records[row]
        url = str((d.get("spec") or {}).get("url") or "")
        m = QMenu(self)
        magnet = str((d.get("spec") or {}).get("platform") or "") in LONG_PLATFORMS
        a = m.addAction("复制磁力链接" if magnet else "复制链接", lambda: QGuiApplication.clipboard().setText(url))
        a.setEnabled(bool(url))
        if not magnet:                        # (v0.14: a magnet would start another BT program)
            a = m.addAction("在浏览器打开链接", lambda: QDesktopServices.openUrl(QUrl(url)))
            a.setEnabled(bool(url))
        folder = str(d.get("folder") or "")
        a = m.addAction("打开文件夹", lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(folder)))
        a.setEnabled(bool(folder) and os.path.isdir(folder))
        m.addSeparator()
        m.addAction("删除所选记录", self.delete_selected)
        m.exec(self.table.viewport().mapToGlobal(pos))
        m.deleteLater()

    def _selected_rows(self) -> list[int]:
        sm = self.table.selectionModel()
        if sm is None:
            return []
        return sorted({idx.row() for idx in sm.selectedRows() if 0 <= idx.row() < len(self.records)})

    def delete_selected(self) -> int:
        rows = self._selected_rows()
        if not rows:
            return 0
        keys = [archive_record_key(self.records[r]) for r in rows]
        n = delete_archive_entries(keys)
        if n:
            self.refresh()
        return n

    def clear_all(self) -> int:
        if not self.records:
            return 0
        ans = QMessageBox.question(
            self,
            "清空历史归档",
            f"确定永久清除全部 {len(self.records)} 条历史归档记录？（不会删除已下载的本地文件）",
            QMessageBox.Yes | QMessageBox.Cancel,
            QMessageBox.Cancel,
        )
        if ans != QMessageBox.Yes:
            return 0
        n = clear_archive()
        self.refresh()
        return n
