"""Playback tools of the portal's player window: A-B loop, bookmarks, resume memory, stepping, rotation, sleep timer.

Nothing here knows about the portal.  Tools that drive a player take a ``player_getter`` returning a
``CinemaPlayerWidget`` (or None); the others take plain callbacks and milliseconds.  Every tool has an idempotent
``shutdown()``.

Privacy: everything is RAM-only by default.  ``ResumeMemory.set_persistent(True)`` stores movie ids and positions only
(no titles, no URLs); switching it off deletes what it stored.
"""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import time

from PySide6.QtCore import QObject, QTimer, Signal

from ...core.db_diag import log_step

BOOKMARK_FILE = "db_bookmarks.json"
SETTING_KEY = "db_player/remember"
AB_MIN_MS = 500
BOOKMARK_MAX = 100
BOOKMARK_MERGE_MS = 1000
RESUME_MAX = 200
RESUME_MIN_MS = 5000
RESUME_TAIL_MS = 15_000
RESUME_DONE_RATIO = 0.95
STEP_MS = 40
_SOURCE_ID = "db"
_KEY_RE = re.compile(r"^[A-Za-z0-9:_.-]{1,80}$")


def _clean_key(key: object) -> str:
    """A storable key: a movie id shape only; anything that could be a title or a URL becomes ''."""
    text = str(key or "").strip()
    return text if _KEY_RE.match(text) else ""


def sanitize_storage_key(raw: object, *, fallback_prefix: str = "vhub") -> str:
    """Return a deterministic ``_KEY_RE``-clean key (``^[A-Za-z0-9:_.-]{1,80}$``).

    Already-clean keys are returned unchanged. Keys containing disallowed characters (slashes,
    spaces, query params, Unicode) or exceeding 80 chars are sanitized to ASCII tokens plus a
    deterministic 12-char SHA-256 digest so distinct items never collide and raw URLs/titles
    never leak to disk.
    """
    text = str(raw or "").strip()
    if text and _KEY_RE.match(text):
        return text
    digest = hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:12]
    prefix = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(fallback_prefix or "vhub")).strip("_.-") or "vhub"
    parts = text.split(":", 1)
    if len(parts) == 2:
        site_part = re.sub(r"[^A-Za-z0-9_.-]+", "_", parts[0]).strip("_")[:24]
        id_part = re.sub(r"[^A-Za-z0-9_.-]+", "_", parts[1]).strip("_")[:36]
        head = f"{site_part}:{id_part}" if (site_part and id_part) else (site_part or id_part or prefix)
    else:
        cleaned = re.sub(r"[^A-Za-z0-9:_.-]+", "_", text).strip("_")[:60]
        head = cleaned or prefix
    max_head = 80 - 1 - len(digest)
    head = head[:max_head].rstrip("_:.-") or prefix[:max_head]
    candidate = f"{head}-{digest}"
    if not _KEY_RE.match(candidate):
        candidate = f"vhub:{digest}"
    return candidate


def _ms(value: object) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError, OverflowError):
        return 0


# ---------------------------------------------------------------------------------------------------- A-B loop
class AbLoop(QObject):
    """``mark(pos)`` sets A, then B, then clears; ``on_position(pos)`` jumps back to A once B is reached."""

    changed = Signal(str)  # "none" | "a" | "ab"

    def __init__(self, set_position: Callable[[int], object], parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._set_position = set_position
        self._a: int | None = None
        self._b: int | None = None
        self._shut = False

    @property
    def state(self) -> str:
        return "none" if self._a is None else ("a" if self._b is None else "ab")

    @property
    def points(self) -> tuple[int | None, int | None]:
        return self._a, self._b

    def mark(self, position_ms: int) -> str:
        """Returns the new state.  A second mark closer than 500 ms to A is ignored (state stays "a")."""
        if self._shut:
            return "none"
        pos = _ms(position_ms)
        if self._a is None:
            self._a = pos
        elif self._b is None:
            if abs(pos - self._a) < AB_MIN_MS:
                return "a"
            self._a, self._b = min(self._a, pos), max(self._a, pos)
        else:
            self._a = self._b = None
        self.changed.emit(self.state)
        return self.state

    def clear(self) -> None:
        if self._a is None and self._b is None:
            return
        self._a = self._b = None
        self.changed.emit("none")

    def on_position(self, position_ms: int) -> bool:
        """Feed every position change; True when it jumped back to A."""
        if self._shut or self._a is None or self._b is None or _ms(position_ms) < self._b:
            return False
        self._set_position(self._a)
        return True

    def shutdown(self) -> None:
        self._shut = True
        self._a = self._b = None


# --------------------------------------------------------------------------------------------------- bookmarks
class BookmarkList(QObject):
    """Bookmarks (milliseconds) per movie key.  RAM-only unless ``ResumeMemory`` turns persistence on."""

    changed = Signal(str)  # key

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._marks: dict[str, list[int]] = {}
        self._path: Path | None = None

    def add(self, key: str, ms: int) -> bool:
        """False when it merges into an existing bookmark (within 1 s) or the key already holds 100."""
        key = str(key or "")
        marks = self._marks.get(key, [])
        pos = _ms(ms)
        if not key or len(marks) >= BOOKMARK_MAX or any(abs(m - pos) <= BOOKMARK_MERGE_MS for m in marks):
            return False
        self._marks[key] = sorted([*marks, pos])
        self._notify(key)
        return True

    def remove(self, key: str, ms: int) -> bool:
        marks = self._marks.get(str(key or ""))
        if not marks or _ms(ms) not in marks:
            return False
        marks.remove(_ms(ms))
        if not marks:
            del self._marks[key]
        self._notify(key)
        return True

    def list(self, key: str) -> list[int]:
        return [*self._marks.get(str(key or ""), ())]

    def clear(self) -> None:
        keys = [*self._marks]
        self._marks.clear()
        for key in keys:
            self._notify(key)

    def _notify(self, key: str) -> None:
        self._save()
        self.changed.emit(key)

    # persistence, driven by ResumeMemory
    def _attach_file(self, path: Path) -> None:
        self._path = path
        self._load()
        self._save()

    def _detach_file(self) -> bool:
        """Stop saving and delete the file; True when there was one and it is gone."""
        path, self._path = self._path, None
        if path is None:
            return False
        try:
            existed = path.exists()
            path.unlink(missing_ok=True)
            path.with_suffix(".tmp").unlink(missing_ok=True)
            return existed
        except OSError as exc:
            log_step("player", "bookmarks_delete", False, type(exc).__name__)
            return False

    def _load(self) -> None:
        if self._path is None or not self._path.is_file():
            return
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            log_step("player", "bookmarks_load", False, type(exc).__name__)
            return
        if not isinstance(data, dict):
            return
        for key, marks in data.items():
            clean = _clean_key(key)
            if not clean or not isinstance(marks, (list, tuple)):
                continue
            kept = self._marks.setdefault(clean, [])
            for m in sorted(_ms(v) for v in marks if isinstance(v, int)):
                if len(kept) < BOOKMARK_MAX and all(abs(m - k) > BOOKMARK_MERGE_MS for k in kept):
                    kept.append(m)
            kept.sort()

    def _save(self) -> None:
        if self._path is None:
            return
        tmp = self._path.with_suffix(".tmp")
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            data = {_clean_key(k): v for k, v in self._marks.items() if _clean_key(k) and v}
            tmp.write_text(json.dumps(data), encoding="utf-8")
            os.replace(tmp, self._path)
        except OSError as exc:
            log_step("player", "bookmarks_save", False, type(exc).__name__)

    def shutdown(self) -> None:
        self._path = None
        self._marks.clear()


# ------------------------------------------------------------------------------------------------ resume memory
@dataclass(frozen=True)
class PersistResult:
    """Outcome of ``set_persistent``: what is on now, and what switching off deleted."""

    enabled: bool
    ok: bool = True
    deleted_positions: int = 0
    deleted_bookmarks: bool = False


def _default_dir() -> Path:
    from ...core.db_credentials import default_credentials_path

    return default_credentials_path().parent


def _default_settings():
    from PySide6.QtCore import QSettings

    from ...core.settings import app_dir
    from ..viewer import UI_STATE_FILE

    return QSettings(str(app_dir() / UI_STATE_FILE), QSettings.IniFormat)


class ResumeMemory:
    """Last position per movie key: an LRU of 200 in RAM, optionally mirrored to a private ``CinemaStore``.

    Persistence is off by default and follows the QSettings key ``db_player/remember``.  It covers the bookmarks of
    ``bookmarks`` too.  Only ids and milliseconds are written; the database is separate from the cinema's own one.
    """

    def __init__(self, bookmarks: BookmarkList | None = None, *, base_dir: Path | None = None,
                 settings_factory: Callable[[], object] | None = None) -> None:
        self._bookmarks = bookmarks
        self._base_dir = base_dir
        self._settings_factory = settings_factory or _default_settings
        self._pos: OrderedDict[str, tuple[int, int]] = OrderedDict()
        self._store = None
        if self._setting():
            self._enable()

    @property
    def persistent(self) -> bool:
        return self._store is not None

    def get(self, key: str) -> int:
        """Milliseconds to resume at, 0 when there is nothing worth resuming."""
        hit = self._pos.get(str(key or ""))
        return hit[0] if hit is not None else 0

    def put(self, key: str, position_ms: int, duration_ms: int) -> None:
        """Remember; under 5 s is ignored, over 95 % or less than 15 s left forgets the movie."""
        key, pos, dur = str(key or ""), _ms(position_ms), _ms(duration_ms)
        if not key or pos < RESUME_MIN_MS:
            return
        if dur > 0 and (pos > dur * RESUME_DONE_RATIO or dur - pos < RESUME_TAIL_MS):
            self.forget(key)
            return
        self._pos[key] = (pos, dur)
        self._pos.move_to_end(key)
        self._write(key, pos, dur)
        while len(self._pos) > RESUME_MAX:
            old, _ = self._pos.popitem(last=False)
            self._erase(old)

    def forget(self, key: str) -> None:
        self._pos.pop(str(key or ""), None)
        self._erase(str(key or ""))

    def set_persistent(self, on: bool) -> PersistResult:
        """Switch disk storage.  On: current RAM data is stored too.  Off: the stored rows and the bookmark file are
        deleted (counts in the result); RAM data stays until the app ends."""
        ok = self._save_setting(bool(on))
        if on:
            if self._store is None and not self._enable():
                self._save_setting(False)
                return PersistResult(False, False)
            return PersistResult(True, ok)
        rows, rows_ok = self._disable()
        return PersistResult(False, ok and rows_ok, rows[0], rows[1])

    def _dir(self) -> Path:
        return Path(self._base_dir) if self._base_dir is not None else _default_dir()

    def _setting(self) -> bool:
        try:
            return str(self._settings_factory().value(SETTING_KEY, "")).lower() in ("1", "true")
        except Exception as exc:  # noqa: BLE001 - a broken settings file means "off"
            log_step("player", "remember_setting", False, type(exc).__name__)
            return False

    def _save_setting(self, on: bool) -> bool:
        try:
            st = self._settings_factory()
            st.setValue(SETTING_KEY, "1" if on else "0")
            st.sync()
            return True
        except Exception as exc:  # noqa: BLE001
            log_step("player", "remember_setting", False, type(exc).__name__)
            return False

    def _enable(self) -> bool:
        try:
            from ...core.cinema_store import CinemaStore

            self._store = CinemaStore(base_dir=self._dir())
            stored = self._store.list_history(limit=RESUME_MAX)
        except Exception as exc:  # noqa: BLE001 - sqlite / disk
            log_step("player", "remember_on", False, type(exc).__name__)
            self._store = None
            return False
        live, self._pos = self._pos, OrderedDict()
        for row in reversed(stored):
            if row.source_id == _SOURCE_ID:
                self._pos[row.item_key] = (row.position_ms, row.duration_ms)
        for key, value in live.items():
            self._pos[key] = value
            self._pos.move_to_end(key)
            self._write(key, *value)
        while len(self._pos) > RESUME_MAX:
            self._erase(self._pos.popitem(last=False)[0])
        if self._bookmarks is not None:
            self._bookmarks._attach_file(self._dir() / BOOKMARK_FILE)
        return True

    def _disable(self) -> tuple[tuple[int, bool], bool]:
        store, self._store = self._store, None
        marks = self._bookmarks._detach_file() if (self._bookmarks is not None and store is not None) else False
        if store is None:
            return (0, False), True
        count = 0
        try:
            import sqlite3

            conn = sqlite3.connect(str(store.db_path), timeout=5.0)
            try:
                conn.execute("PRAGMA secure_delete=ON")
                count = conn.execute("DELETE FROM watch_history WHERE source_id = ?", (_SOURCE_ID,)).rowcount
                conn.commit()
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            finally:
                conn.close()
        except Exception as exc:  # noqa: BLE001
            log_step("player", "remember_off", False, type(exc).__name__)
            return (count, marks), False
        return (count, marks), True

    def _write(self, key: str, pos: int, dur: int) -> None:
        clean = _clean_key(key)
        if self._store is None or not clean:
            return
        try:
            from ...core.cinema_models import CinemaItem

            item = CinemaItem(key=clean, title=clean, source_id=_SOURCE_ID, source_name="")
            self._store.record_progress(item, route_name="", episode_index=0, episode_name="", episode_url="",
                                        position_ms=pos, duration_ms=dur)
        except Exception as exc:  # noqa: BLE001
            log_step("player", "remember_write", False, type(exc).__name__)

    def _erase(self, key: str) -> None:
        clean = _clean_key(key)
        if self._store is None or not clean:
            return
        try:
            self._store.delete_history(clean)
        except Exception as exc:  # noqa: BLE001
            log_step("player", "remember_erase", False, type(exc).__name__)

    def shutdown(self) -> None:
        store, self._store = self._store, None
        if store is not None:
            store.close()
        self._pos.clear()


# --------------------------------------------------------------------------------------------------- frame step
class FrameStepper:
    """Approximate frame stepping: pause, then move by one frame time (40 ms when the rate is unknown)."""

    def __init__(self, player_getter: Callable[[], object | None]) -> None:
        self._get = player_getter

    def step_ms(self) -> int:
        mp = getattr(self._get(), "_mp", None)
        try:
            md = mp.metaData()
            fps = float(md.value(md.Key.VideoFrameRate) or 0)
            if 5.0 <= fps <= 240.0:
                return max(1, round(1000 / fps))
        except Exception:  # noqa: BLE001 - no media / no metadata
            pass
        return STEP_MS

    def step(self, direction: int = 1) -> int:
        """Step forward (> 0) or backward; returns the new position, -1 when there is nothing to step."""
        mp = getattr(self._get(), "_mp", None)
        if mp is None:
            return -1
        try:
            dur = int(mp.duration())
            if dur <= 0:
                return -1
            mp.pause()
            target = int(mp.position()) + (self.step_ms() if direction >= 0 else -self.step_ms())
            target = max(0, min(dur - 1, target))
            mp.setPosition(target)
            return target
        except RuntimeError:  # C++ side gone
            return -1


# ----------------------------------------------------------------------------------------------- rotate / mirror
class FrameTransform(QObject):
    """Rotation (0/90/180/270) and mirroring by forwarding frames through an intermediate ``QVideoSink``.

    Default state: untouched (the player renders straight into its video widget).  Otherwise ``player._mp`` renders
    into our sink and copies go on to the widget's sink.

    What the owner must do on ``transform_changed``: ``player.video_sink()`` (= ``mp.videoSink()``) is another object
    now, so re-run ``JavdbPlayerHost._attach_media_player_hooks(player._mp)`` and, when the mini window is active,
    ``attach`` it again.  The sink stays alive for the lifetime of this object, so a late disconnect from it is safe.
    Screenshots and the mini window see the ORIGINAL orientation (they read the player's sink).

    It re-applies itself after ``playback_generation_changed`` (new source or a recreated ``_mp``); ``sync()`` forces it.
    """

    transform_changed = Signal(int, bool)  # rotation, mirrored

    def __init__(self, player_getter: Callable[[], object | None], parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._get = player_getter
        self._rotation = 0
        self._mirrored = False
        self._sink = None
        self._mp = None          # the media player our sink is installed on
        self._target = None
        self._signal_owner = None
        self._shut = False

    @property
    def rotation(self) -> int:
        return self._rotation

    @property
    def mirrored(self) -> bool:
        return self._mirrored

    @property
    def active(self) -> bool:
        return bool(self._rotation or self._mirrored)

    def rotate(self) -> int:
        self._set((self._rotation + 90) % 360, self._mirrored)
        return self._rotation

    def toggle_mirror(self) -> bool:
        self._set(self._rotation, not self._mirrored)
        return self._mirrored

    def reset(self) -> None:
        self._set(0, False)

    def _set(self, rotation: int, mirrored: bool) -> None:
        if self._shut or (rotation, mirrored) == (self._rotation, self._mirrored):
            return
        self._rotation, self._mirrored = rotation, mirrored
        self.sync()
        if self._sink is not None and self._mp is not None:
            self._forward(self._sink.videoFrame())  # a paused picture turns at once
        self.transform_changed.emit(rotation, mirrored)

    def sync(self) -> None:
        """Make the player's output match the current state (idempotent)."""
        if self._shut:
            return
        player = self._get()
        self._watch(player)
        mp = getattr(player, "_mp", None)
        widget = getattr(player, "_video_widget", None)
        if mp is None or widget is None:
            self._mp = self._target = None
            return
        try:
            if self.active:
                if self._sink is None:
                    from PySide6.QtMultimedia import QVideoSink

                    self._sink = QVideoSink(self)
                    self._sink.videoFrameChanged.connect(self._forward)
                self._target = widget.videoSink()
                if mp.videoSink() is not self._sink:
                    frame = mp.videoSink().videoFrame() if mp.videoSink() is not None else None
                    self._mp = mp
                    mp.setVideoSink(self._sink)
                    if frame is not None and frame.isValid() and not self._sink.videoFrame().isValid():
                        self._sink.setVideoFrame(frame)
                self._mp = mp
            elif self._mp is not None:
                self._restore(mp, widget)
        except RuntimeError as exc:
            log_step("player", "transform", False, str(exc))
            self._mp = self._target = None

    def _restore(self, mp, widget) -> None:
        self._mp = self._target = None
        if self._sink is not None and mp.videoSink() is self._sink:
            frame = self._sink.videoFrame()
            mp.setVideoOutput(widget)
            if frame.isValid():
                widget.videoSink().setVideoFrame(frame)

    def _forward(self, frame) -> None:
        target = self._target
        if self._shut or target is None or frame is None or not frame.isValid():
            return
        try:
            from PySide6.QtMultimedia import QtVideo, QVideoFrame

            copy = QVideoFrame(frame)
            copy.setRotation(QtVideo.Rotation(self._rotation))
            copy.setMirrored(self._mirrored)
            target.setVideoFrame(copy)
        except RuntimeError:  # the widget went away first
            self._target = None

    def _watch(self, player) -> None:
        sig = getattr(player, "playback_generation_changed", None)
        if sig is None or player is self._signal_owner:
            return
        self._unwatch()
        sig.connect(self._on_generation)
        self._signal_owner = player

    def _unwatch(self) -> None:
        owner, self._signal_owner = self._signal_owner, None
        if owner is not None:
            try:
                owner.playback_generation_changed.disconnect(self._on_generation)
            except (RuntimeError, TypeError):
                pass

    def _on_generation(self, _generation: int = 0) -> None:
        # emitted before play_episode creates / re-targets the media player: look once it has returned
        QTimer.singleShot(0, self, self._after_generation)

    def _after_generation(self) -> None:
        if self._shut or not self.active:
            return
        before = self._mp
        self.sync()
        if self._mp is not before and self._mp is not None:
            self.transform_changed.emit(self._rotation, self._mirrored)

    def shutdown(self) -> None:
        if self._shut:
            return
        self._unwatch()
        self._rotation, self._mirrored = 0, False
        if self._mp is not None:
            player = self._get()
            try:
                mp, widget = getattr(player, "_mp", None), getattr(player, "_video_widget", None)
                if mp is not None and widget is not None:
                    self._restore(mp, widget)
            except RuntimeError:
                pass
        self._mp = self._target = None
        self._shut = True


# --------------------------------------------------------------------------------------------------- sleep timer
class SleepTimer(QObject):
    """``set(minutes)``, ``set("end")`` (fires on ``notify_finished()``) or ``set(0)`` = off; fires once."""

    tick = Signal(int)       # remaining seconds, 0 when off, -1 in "end" mode
    changed = Signal(str)    # "off" | "timer" | "end"

    def __init__(self, on_fire: Callable[[], object], parent: QObject | None = None, *,
                 clock: Callable[[], float] = time.monotonic) -> None:
        super().__init__(parent)
        self._on_fire = on_fire
        self._clock = clock
        self._deadline = 0.0
        self._mode = "off"
        self._shut = False
        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self._on_tick)

    @property
    def mode(self) -> str:
        return self._mode

    def set(self, value: float | str) -> None:
        if self._shut:
            return
        self._timer.stop()
        if value == "end":
            self._mode = "end"
        else:
            try:
                minutes = float(value)
            except (TypeError, ValueError):
                minutes = 0.0
            self._mode = "timer" if minutes > 0 else "off"
            if self._mode == "timer":
                self._deadline = self._clock() + minutes * 60
                self._timer.start()
        self.changed.emit(self._mode)
        self.tick.emit(self.remaining())

    def remaining(self) -> int:
        if self._mode == "timer":
            return max(0, int(self._deadline - self._clock() + 0.999))
        return -1 if self._mode == "end" else 0

    def notify_finished(self) -> bool:
        """The video ended; True when the "end" mode fired (the owner must not start the next title)."""
        if self._mode != "end":
            return False
        self._fire()
        return True

    def _on_tick(self) -> None:
        left = self.remaining()
        if self._mode == "timer" and left <= 0:
            self._fire()
        else:
            self.tick.emit(left)

    def _fire(self) -> None:
        self.set(0)
        self._on_fire()

    def shutdown(self) -> None:
        self._shut = True
        self._mode = "off"
        try:
            self._timer.stop()
        except RuntimeError:
            pass


__all__ = [
    "AbLoop", "BookmarkList", "FrameStepper", "FrameTransform", "PersistResult", "ResumeMemory", "SleepTimer",
    "BOOKMARK_FILE", "SETTING_KEY", "sanitize_storage_key",
]
