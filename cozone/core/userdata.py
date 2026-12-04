"""收藏不怕丢 (v0.13): ★ / 标签 / 「新」 / 下载时间 kept outside ``library.db``.  No Qt.

Everything else in the index can be rebuilt from the download folder (重建索引); these cannot.  So:

* :func:`collect` - every post with a ★, a tag or 「新」, keyed by platform + work id + date + its file names (up to
  ``NAMES_MAX``), with its ★, tags, 「新」 (and the subscription that brought it) and its 下载时间.  About 1 MB / 0.13 s
  for a 50 000-post library (4 400 such posts).
* :func:`snapshot` - one file a day, ``app_dir()/userdata/userdata-YYYYMMDD.json`` (written to a temp file, then
  replaced); the newest ``KEEP`` are kept, older ones removed (only files of that name pattern: our own).  Nothing is
  written while the library has nothing to keep, so an index that started over never pushes the good snapshots out.
  :func:`daily` is what the main window's daily tick calls (cheap when today's file exists).
* :func:`export` / :func:`load` - the same format for 整理 →「导出收藏与标签…」/「导入…」 (another PC, a reinstall).
* :func:`apply` - an import only adds: ★ on, tags added, 「新」 on, the earlier 下载时间; a post is found by platform +
  work id + date - Instagram / Threads (whose shortcodes may be cut at an "_"), posts without a date and short ids must
  also share a file name (the rule ``Library._moved_copies`` uses).
* :func:`restore_library` (一键恢复, when ``library.db`` cannot be opened or ``quick_check`` finds damage): a new index
  is built from the download folder next to it (``library.db.restoring``; v0.13 final review: also from the earlier
  download folders the snapshot's posts lie in - their platform folders only) and the newest snapshot is put back;
  only then is the bad file (and its -wal / -shm, all of them or none) renamed, never deleted, and the new index takes
  its name.  A restore that is cut short (the program quits, a crash) leaves the bad file where it was: the next start
  offers 一键恢复 again; one with the download folder missing (a drive not connected) never starts.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Callable, Optional

from . import durable as _durable
from . import settings
from .models import LIBRARY_PLATFORMS

from .legacy_names import LEGACY_USERDATA_FORMAT

FORMAT = "cozone-userdata"
VERSION = 1
KEEP = 7                         # daily snapshots kept
NAMES_MAX = 3                    # file names kept per post (one shared name is enough to find it again)
SNAP_DIR = "userdata"
_SNAP = re.compile(r"^userdata-(\d{8})\.json$")
SPLIT_ID_PLATFORMS = ("instagram", "threads")     # (library._SPLIT_ID_PLATFORMS)
DAMAGED_PREFIX = "library-damaged-"
RETRY_S = 3600                   # (v0.13 final review) a daily snapshot that failed is tried again an hour later
# 一键恢复 refused before anything changed (v0.13 final review)
NO_ROOT = "下载目录不存在：{root}，连接外接硬盘或网络盘后再点「恢复索引」"
NO_FILES = ("下载目录里没有找到任何作品文件（{root}）：没有做任何改动。请确认「设置」里的下载目录没错、"
            "外接硬盘或网络盘已连接；确实没有作品时点「仍然恢复」")
EARLIER_ROOTS = "（另外扫描了以前的下载目录：{roots}）"

_lock = threading.Lock()
_checked: dict[str, str] = {}     # app dir -> the day ``daily`` last looked (no file system work every minute)
_retry: dict[str, tuple[str, float]] = {}    # app dir -> (the day, no new try before) after a snapshot that failed


class UserDataError(ValueError):
    """Not a file this program exported (or a newer format)."""


# ====================================================================== the format
def collect(lib, now: Optional[float] = None, root: str = "") -> dict:
    """The user data of ``lib`` (a ``core.library.Library``) as the snapshot / export format."""
    posts = []
    base = os.path.normcase(os.path.normpath(root)).rstrip("\\/") if root else ""     # (a drive root: "e:")
    for d in lib.user_data():
        folder = str(d.get("folder") or "")
        rel = folder
        if base and os.path.normcase(os.path.normpath(folder)).startswith(base + os.sep):
            rel = os.path.normpath(folder)[len(base) + 1:]
        e = {"p": d["platform"], "w": d["work_id"], "d": d["date"], "f": rel, "n": list(d["names"][:NAMES_MAX])}
        if d.get("favorite"):
            e["fav"] = 1
        if d.get("tags"):
            e["tags"] = list(d["tags"])
        if d.get("is_new"):
            e["new"] = 1
        if d.get("new_src"):
            e["src"] = str(d["new_src"])
        if float(d.get("added_at") or 0) > 0:
            e["at"] = round(float(d["added_at"]), 1)
        posts.append(e)
    return {"format": FORMAT, "version": VERSION, "created": round(time.time() if now is None else now, 1),
            "root": str(root or ""), "posts": posts}


def counts(data: dict) -> dict:
    """``{"posts", "favorites", "tagged", "new"}`` of a snapshot / export."""
    posts = data.get("posts") or []
    return {"posts": len(posts), "favorites": sum(1 for p in posts if p.get("fav")),
            "tagged": sum(1 for p in posts if p.get("tags")), "new": sum(1 for p in posts if p.get("new"))}


def _write(path: Path, data: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), "utf-8")
        _durable.fsync_replace(tmp, path)            # v0.17: on the disk before the replace (a power cut)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass
    return path


def export(lib, path, root: str = "", now: Optional[float] = None) -> dict:
    """「导出收藏与标签…」: write :func:`collect` to ``path`` (nothing is written when there is nothing to keep).
    Returns its :func:`counts`."""
    data = collect(lib, now, root)
    if data["posts"]:
        _write(Path(path), data)
    return counts(data)


def load(path) -> dict:
    """Read a snapshot / export; ``UserDataError`` (Chinese text) when it is not one."""
    try:
        with open(path, "rb") as fh:
            data = json.loads(fh.read().decode("utf-8-sig"))
    except (OSError, UnicodeDecodeError, ValueError) as e:
        raise UserDataError(f"无法读取：{e}") from e
    if (not isinstance(data, dict) or data.get("format") not in (FORMAT, LEGACY_USERDATA_FORMAT)
            or not isinstance(data.get("posts"), list)):
        raise UserDataError("收藏与标签备份无效，请选择从作品库导出的文件")
    try:
        version = int(data.get("version") or 0)
    except (TypeError, ValueError):
        raise UserDataError("收藏与标签备份无效，请选择从作品库导出的文件") from None
    if version > VERSION:
        raise UserDataError("文件来自较新版本，请升级后导入")
    return data


def _entry(p: dict) -> dict | None:
    """One post of the file as ``Library.apply_user_data`` takes it; None when it is not one (an entry edited by hand
    is skipped, never fatal)."""
    if not isinstance(p, dict) or not p.get("p") or p.get("w") in (None, ""):
        return None
    tags, names = p.get("tags") or [], p.get("n") or []
    try:
        return {"platform": str(p["p"]), "work_id": str(p["w"]), "date": str(p.get("d") or ""),
                "folder": str(p.get("f") or ""), "favorite": bool(p.get("fav")),
                "names": [str(n) for n in names if n] if isinstance(names, list) else [],
                "tags": [str(t) for t in tags] if isinstance(tags, list) else [], "is_new": bool(p.get("new")),
                "new_src": str(p.get("src") or ""), "added_at": float(p.get("at") or 0)}
    except (TypeError, ValueError):
        return None


def needs_name(e: dict) -> bool:
    """An entry is only matched to a post that shares one of its file names: Instagram / Threads (an id cut at its
    "_" can be another post's), a post without a date, a work id shorter than 3 characters."""
    return e["platform"] in SPLIT_ID_PLATFORMS or not e["date"] or len(e["work_id"]) < 3


def apply(lib, data: dict) -> dict:
    """「导入…」 / the restore: put the user data of ``data`` back (only adds).  ``{"entries", "matched", "posts",
    "missed"}`` (see ``Library.apply_user_data``)."""
    entries = [e for e in (_entry(p) for p in data.get("posts") or []) if e is not None]
    return lib.apply_user_data(entries, needs_name)


def import_file(lib, path) -> dict:
    return apply(lib, load(path))


def summary(res: dict, source: str) -> str:
    """The line an import / restore ends with; ``source`` e.g. 「2026-11-05 的快照」 or 「「备份.json」」."""
    lead = " " if source[:1].isascii() and source[:1].isalnum() else ""
    if res.get("posts"):
        text = f"从{lead}{source}接回了 {res['posts']} 个作品的收藏 / 标签 / 新"
    elif res.get("matched"):
        text = f"{source}里的 {res['matched']} 个作品的收藏 / 标签 / 新都已在资料库里"
    else:
        text = f"{source}里的作品在资料库里都没有找到"
    if res.get("missed") and (res.get("posts") or res.get("matched")):
        text += f"（{res['missed']} 个作品在资料库里没有找到）"
    return text


# ====================================================================== daily snapshots
def snapshot_dir() -> Path:
    return settings.app_dir() / SNAP_DIR


def snapshots() -> list[tuple[str, Path]]:
    """``[(YYYYMMDD, path)]`` of the snapshots, newest first."""
    try:
        names = os.listdir(snapshot_dir())
    except OSError:
        return []
    out = [(m.group(1), snapshot_dir() / n) for n in names if (m := _SNAP.match(n))]
    return sorted(out, reverse=True)


def newest() -> tuple[str, dict] | None:
    """(YYYY-MM-DD, data) of the newest snapshot that can be read; None when there is none."""
    for day, p in snapshots():
        try:
            return f"{day[:4]}-{day[4:6]}-{day[6:]}", load(p)
        except UserDataError:
            continue
    return None


def snapshot(lib, now: Optional[float] = None, keep: int = KEEP, root: str = "") -> Path | None:
    """Today's snapshot (replacing one of the same day), then only the newest ``keep`` stay.  None (nothing written,
    nothing removed) when the library has nothing to keep."""
    now = time.time() if now is None else now
    data = collect(lib, now, root)
    if not data["posts"]:
        return None
    day = time.strftime("%Y%m%d", time.localtime(now))
    path = _write(snapshot_dir() / f"userdata-{day}.json", data)
    for _day, old in snapshots()[max(1, int(keep)):]:
        try:
            old.unlink()                     # (our own snapshot files only: userdata-YYYYMMDD.json)
        except OSError:
            pass
    return path


def daily(lib, now: Optional[float] = None, root: str = "") -> Path | None:
    """The main window's daily tick (every minute): a snapshot when today has none yet.  Never raises.  One that
    failed (an index that cannot be read, a full or read-only disk) is tried again ``RETRY_S`` later - not on every
    tick (``collect`` runs on the GUI thread) - and on the next day at once."""
    if lib is None:
        return None
    now = time.time() if now is None else now
    day = time.strftime("%Y%m%d", time.localtime(now))
    key = str(settings.app_dir())
    with _lock:
        if _checked.get(key) == day:
            return None
        when = _retry.get(key)
        if when is not None and when[0] == day and now < when[1]:
            return None
        _checked[key] = day
    try:
        if (snapshot_dir() / f"userdata-{day}.json").is_file():
            return None
        return snapshot(lib, now, root=root)
    except Exception:  # noqa: BLE001 - a snapshot must never disturb the program; tried again later
        with _lock:
            _checked.pop(key, None)
            _retry[key] = (day, now + RETRY_S)
        return None


def _reset_for_tests() -> None:
    with _lock:
        _checked.clear()
        _retry.clear()


# ====================================================================== 一键恢复
CHECK_FILE = "check.json"         # (in the snapshot folder) the last quick_check that passed / one asked for
CHECK_EVERY_S = 24 * 3600


def _check_path() -> Path:
    return snapshot_dir() / CHECK_FILE


def check_due(now: Optional[float] = None) -> bool:
    """Whether the start-up should run ``quick_check`` (0.3 s at 50 000 posts): at most once a day, and at once after
    the library window ran into damage (:func:`request_check`)."""
    now = time.time() if now is None else now
    try:
        d = json.loads(_check_path().read_text("utf-8"))
        return bool(d.get("asked")) or not (0 <= now - float(d.get("ok_at") or 0) < CHECK_EVERY_S)
    except (OSError, ValueError, TypeError, AttributeError):
        return True


def check_passed(now: Optional[float] = None) -> None:
    try:
        _write(_check_path(), {"ok_at": round(time.time() if now is None else now, 1)})
    except OSError:
        pass


def request_check() -> None:
    """The library window got 「database disk image is malformed」: the next start checks (and offers 一键恢复)."""
    try:
        try:
            d = json.loads(_check_path().read_text("utf-8"))
        except (OSError, ValueError):
            d = {}
        d = d if isinstance(d, dict) else {}
        d["asked"] = True
        _write(_check_path(), d)
    except OSError:
        pass


def damage_error(text: str) -> bool:
    """An SQLite error text that means a damaged index (not a locked or missing one)."""
    low = str(text or "").lower()
    return "malformed" in low or "not a database" in low or "corrupt" in low


def problem(path) -> str:
    """Why ``library.db`` cannot be used ('' = it is fine): it is no database / a page is damaged.  A locked or
    unreadable file is no damage ('' too: the caller's own open fails and says so)."""
    try:
        c = sqlite3.connect(str(path), timeout=2)
    except sqlite3.Error:
        return ""
    try:
        r = c.execute("PRAGMA quick_check(1)").fetchone()
        res = str(r[0]) if r is not None else "ok"
        return "" if res == "ok" else res
    except sqlite3.DatabaseError as e:
        text = str(e)
        low = text.lower()
        if "locked" in low or "unable to open" in low or "disk i/o" in low or "readonly" in low:
            return ""
        return text
    finally:
        c.close()


def set_aside(path) -> Path:
    """Rename the damaged index (and its -wal / -shm) to ``library-damaged-<time>.db``; never deletes.  Raises
    OSError when the main file or one of its side files cannot be renamed - what moved is put back, nothing has
    changed then (v0.13 final review: SQLite reads any valid -wal it finds next to a database, so a -wal left behind
    would be read into the new index)."""
    src = Path(path)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    dest = src.with_name(f"{DAMAGED_PREFIX}{stamp}{src.suffix or '.db'}")
    n = 1
    while any(Path(str(dest) + s).exists() for s in ("", "-wal", "-shm")):
        n += 1
        dest = src.with_name(f"{DAMAGED_PREFIX}{stamp}-{n}{src.suffix or '.db'}")
    os.rename(src, dest)
    moved: list[str] = []
    for s in ("-wal", "-shm"):
        side = Path(str(src) + s)
        if side.exists():
            try:
                os.rename(side, Path(str(dest) + s))
                moved.append(s)
            except OSError:
                _move_back(dest, src, moved)
                raise
    return dest


def _move_back(dest: Path, src: Path, sides=("-wal", "-shm")) -> None:
    """Put a set-aside index (and the side files of ``sides`` that moved with it) back under its own name."""
    for s in sides:
        try:
            os.rename(Path(str(dest) + s), Path(str(src) + s))
        except OSError:
            pass
    try:
        os.rename(dest, src)
    except OSError:
        pass


def os_error_text(e: OSError) -> str:
    """(v0.13 final review) A short text of why 一键恢复 could not rename / replace a file - the file's name and the
    reason, never the exception with its escaped full paths."""
    name = os.path.basename(str(getattr(e, "filename", "") or "")) or "library.db"
    win = getattr(e, "winerror", None)
    if win in (32, 33):
        return f"{name} 被别的程序占用（WinError {win}）"
    if isinstance(e, PermissionError):
        return f"没有权限改名：{name}" + (f"（WinError {win}）" if win else "")
    why = getattr(e, "strerror", None) or type(e).__name__
    return f"无法改名：{name}（{why}）"


# (a download folder's first level; v0.14: models.LIBRARY_PLATFORMS - youtube too, never bt - not the enum)
PLATFORM_DIRS = frozenset(LIBRARY_PLATFORMS)


def earlier_roots(data: Optional[dict], root) -> list[str]:
    """(v0.13 final review) The download folders other than ``root`` that posts of a snapshot lie in - an entry's folder
    kept as an absolute path, up to its platform folder - and that still exist.  The index of an earlier 下载目录 is
    rebuilt from there too, so 一键恢复 never drops those posts (and their ★ / 标签 with the next snapshots).
    v0.13 regression check: the platform folder is the entry's own platform (an author folder named like a platform -
    x, TikTok, bilibili - is no download folder); the snapshot's own ``root`` counts when its entries are relative to it
    (the 下载目录 changed after the day's snapshot); a folder that holds ``root`` counts too (``restore_library`` scans
    an earlier folder only through its platform folders, never ``root`` again); one inside ``root`` is ``root``'s own
    scan's; ``<earlier>\\<platform>`` of another one (an author named like his own platform) is that one's."""
    base = os.path.normcase(os.path.normpath(str(root or "")))
    cands: dict[str, str] = {}
    snap_root = str((data or {}).get("root") or "")
    for p in (data or {}).get("posts") or []:
        f = str(p.get("f") or "") if isinstance(p, dict) else ""
        plat = str(p.get("p") or "").lower() if isinstance(p, dict) else ""
        if not f or plat not in PLATFORM_DIRS:
            continue
        if not os.path.isabs(f):
            if os.path.isabs(snap_root):
                cands.setdefault(os.path.normcase(os.path.normpath(snap_root)), os.path.normpath(snap_root))
            continue
        parts = Path(f).parts
        top = next((i for i in range(len(parts) - 2, 0, -1) if parts[i].lower() == plat), 0)
        if top:
            other = str(Path(*parts[:top]))
            cands.setdefault(os.path.normcase(os.path.normpath(other)), other)
    out: list[str] = []
    for key, other in cands.items():
        if key == base or key.startswith(base.rstrip("\\/") + os.sep):
            continue                        # (the download folder, or inside it: its own scan walks it)
        parent, last = os.path.split(key.rstrip("\\/"))
        if last.lower() in PLATFORM_DIRS and parent in cands:
            continue                        # (a platform folder of another earlier folder: scanned with that one)
        if os.path.isdir(other):
            out.append(other)
    return out


RESTORING = ".restoring"          # the new index while 一键恢复 builds it (next to library.db; our own file)


class RestoreStopped(RuntimeError):
    """一键恢复 was stopped before it finished (the program quits): nothing has changed."""


class RestoreRefused(RuntimeError):
    """一键恢复 did not start: the download folder is not there (``NO_ROOT``) - nothing has changed."""


class RestoreEmpty(RuntimeError):
    """The download folder holds no file at all while the snapshot has posts (``NO_FILES``): nothing has changed;
    ``allow_empty`` restores all the same (the earlier download folders the snapshot names are scanned then)."""


def _drop_db(db: Path) -> None:
    """Remove an index this module was building and did not finish (``library.db.restoring`` and its side files)."""
    for s in ("", "-wal", "-shm", "-journal"):
        try:
            os.remove(str(db) + s)
        except OSError:
            pass


def _fold_wal(db: Path) -> None:
    """The file alone holds everything (no -wal / -shm beside it): it is renamed next."""
    c = sqlite3.connect(str(db), timeout=10)
    try:
        c.execute("PRAGMA journal_mode=DELETE")
    finally:
        c.close()


def restore_library(path, root, make_lib: Callable, progress: Optional[Callable[[int, str], None]] = None,
                    stop: Optional[Callable[[], bool]] = None, allow_empty: bool = False, skip=()) -> dict:
    """一键恢复: build a new index from ``root`` next to the damaged ``path`` (``make_lib(<path>.restoring)``) and put
    the newest snapshot back into it; only then set the damaged file aside (renamed, never deleted) and give the new
    index its name.  Returns ``{"lib" (``make_lib(path)``), "moved", "scan", "snapshot" (date or ''), "applied",
    "extra" (earlier download folders scanned too), "text"}``.  When it cannot finish - ``stop()``
    (``RestoreStopped``), the damaged file cannot be renamed (``OSError``), the rebuild fails - it raises and nothing
    has changed: the damaged file is still in place (the next start offers 一键恢复 again) and the unfinished new index
    is removed.  v0.13 final review: a download folder that is not there (an external drive not connected) is refused at
    once (``RestoreRefused``), and so is one without a single file while the snapshot has posts (``RestoreEmpty``,
    unless ``allow_empty``); the earlier download folders the snapshot's posts lie in are scanned too
    (``earlier_roots``).  v0.14: ``skip`` - folders no scan walks (the BT folders, ``Settings.bt_skip_dirs``)."""
    path = Path(path)
    skip = [str(s) for s in skip or () if s]
    root = str(root or "")
    if not root or not os.path.isdir(root):
        raise RestoreRefused(NO_ROOT.format(root=root or "（未设置）"))
    tmp = path.with_name(path.name + RESTORING)
    _drop_db(tmp)                                          # (left by a restore that was cut short)
    try:
        lib = make_lib(tmp)
        try:
            scan = lib.scan(root, progress_cb=progress, stop=stop, **({"skip": skip} if skip else {}))
            snap = newest()
            if (snap is not None and snap[1].get("posts") and not scan.get("files") and not allow_empty
                    and not (stop is not None and stop())):
                # (v0.13 regression check: the download folder's own files - an earlier one the snapshot names, its
                # own root included, is scanned only once the user confirmed an empty 下载目录)
                raise RestoreEmpty(NO_FILES.format(root=root))
            extra = []
            others = earlier_roots(snap[1] if snap is not None else None, root)
            for other in others:
                if stop is not None and stop():
                    break
                # (v0.13 regression check: only its platform folders - never a drive's or a shared folder's other
                # files - and never the download folder or another earlier one inside it: each has its own root)
                more = lib.scan(other, progress_cb=progress, stop=stop, tops=PLATFORM_DIRS,
                                skip=[root] + [o for o in others if o != other] + skip)
                extra.append(other)
                for k in ("files", "added", "items"):
                    scan[k] = int(scan.get(k) or 0) + int(more.get(k) or 0)
            if stop is not None and stop():
                raise RestoreStopped("恢复索引已停止")
            applied = apply(lib, snap[1]) if snap is not None else {"entries": 0, "matched": 0, "posts": 0, "missed": 0}
        finally:
            lib.close()                                    # (this thread's connection: the only one)
        _fold_wal(tmp)
        moved = set_aside(path)
    except BaseException:
        _drop_db(tmp)
        raise
    try:
        os.replace(tmp, path)
    except OSError:
        _move_back(moved, path)          # the damaged file back with its side files (if even that fails, the new
        _drop_db(tmp)                    # index stays at .restoring)
        raise
    lib = make_lib(path)
    if snap is not None:
        text = summary(applied, f"{snap[0]} 的快照")
    else:
        text = "没有找到收藏与标签的快照：收藏 / 标签 / 新没能接回"
    if extra:
        text += EARLIER_ROOTS.format(roots="、".join(extra))
    return {"lib": lib, "moved": str(moved), "scan": scan, "snapshot": snap[0] if snap else "", "applied": applied,
            "extra": extra, "text": text}
