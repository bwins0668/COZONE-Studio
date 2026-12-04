"""清理: find (``scan``) and remove (``apply``) the disposable files COZONE leaves behind.

Categories (``CleanupCategory.key`` -> label):

    thumbs           缩略图缓存            %APPDATA%\\COZONE\\thumbs (regenerated on demand)
    parts            残留的断点续传文件     ``*.part`` / ``*.part.json`` / DASH temps ``*.fv.m4v`` ``*.fa.m4a``
                                           (v0.14: native YouTube streams before their merge, ``*.ogstream``)
                                           under the download root, untouched for :data:`PART_AGE_DAYS`; v0.14:
                                           never in ``<download root>\\bt`` (BT downloads keep such names), nor
                                           in the other BT folders ``scan(bt_dirs=...)`` names
    probe_tmp        探测临时目录           %APPDATA%\\COZONE\\probe_tmp (health probes; normally empty)
    old_logs         旧日志                 per-task log folders older than :data:`LOG_AGE_DAYS` (the same rule as
                                           ``scheduler.prune_logs``) and rotated ``app.log.N`` / ``scheduler.log.N``
    old_extractors   内核旧版本             ``extractors/gallery_dl-*`` / ``yt_dlp-*`` that are not the active
                                           version and older than ``updater.PRUNE_GRACE``, plus stale ``tmp/``
                                           downloads; the whole category is skipped while an update is running
    old_diagnostics  旧诊断包               ``diagnostics/*.zip`` older than :data:`DIAG_AGE_DAYS`
    settings_bad     损坏的旧设置文件        ``settings.json.bad`` (kept by Settings.load for inspection) and, v0.17,
                                           the later ones ``settings.json.bad-YYYYmmdd-HHMMSS[-n]``; never a
                                           ``*.bak`` (the last good version)

``scan`` never deletes anything and only needs two roots, so a fake tree in a temp dir is enough to test
it.  ``apply`` deletes per category, file by file: a file in use (PermissionError) or anything else that
fails is recorded in ``CleanupResult.errors`` and the rest continues.  Media files and caption ``.txt``
are never candidates: under the download root only the temp-suffix files above are ever touched, and
``apply`` re-checks every path against a per-category white list (``_allowed``) before removing it, so
even a stale or hand-built plan cannot reach ``cookies/``, ``library.db-wal``, ``tasks_archive.jsonl``
or ``extractors/current.json``; extractor directories are re-checked against ``current.json`` at apply
time.  ``scan(exclude_dirs=...)`` keeps the ``.part`` files of folders an unfinished task still owns.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Optional

from .models import BT_FOLDER

PART_AGE_DAYS = 7
LOG_AGE_DAYS = 14          # keep in step with scheduler.prune_logs(days=14)
DIAG_AGE_DAYS = 30
# THE temp-file suffix table (audit C4): ``library.is_indexable`` never indexes these and ``scan`` cleans
# them once stale.  ``.part`` / ``.part.json`` = MediaDownloader resume file + chunk map, ``.fv.m4v`` /
# ``.fa.m4a`` = DASH halves (engines/common.download_dash), ``.temp`` = merge_streams output, ``.tmp`` =
# write_caption's ``<name>.txt.tmp``, ``.ytdl`` + ``.part-FragN`` = yt-dlp's own temp files.
PART_SUFFIXES = (".part", ".part.json", ".fv.m4v", ".fa.m4a", ".temp", ".tmp", ".ytdl", ".ogstream")
_FRAG_RE = re.compile(r"\.part-frag\d+(\.part)?$", re.I)
_ROTATED_LOG_RE = re.compile(r"^(app|scheduler)\.log\.\d+$")
_EXTRACTOR_DIR_RE = re.compile(r"^(gallery_dl|yt_dlp)-")

LABELS = {
    "thumbs": "缩略图缓存",
    "parts": "残留的断点续传文件（超过 7 天未变动的 .part / DASH / 合并等临时文件）",
    "probe_tmp": "平台探测临时目录",
    "old_logs": "旧日志（14 天前的任务日志、轮转的 app.log / scheduler.log）",
    "old_extractors": "内核旧版本（已不再使用的 gallery-dl / yt-dlp 副本）",
    "old_diagnostics": "30 天前的诊断包",
    "settings_bad": "损坏的旧设置文件（settings.json.bad）",
    "config_files": "配置文件夹中的临时与损坏文件（超过 1 天，不含备份）",
}
ORDER = ["thumbs", "parts", "probe_tmp", "old_logs", "old_extractors", "old_diagnostics", "settings_bad",
         "config_files"]
# settings.json.bad and (v0.17, durable.set_aside) settings.json.bad-YYYYmmdd-HHMMSS[-n]; never settings.json.bak
_SETTINGS_BAD_RE = re.compile(r"settings\.json\.bad(-\d{8}-\d{6}(-\d)?)?\Z", re.IGNORECASE)
_CONFIG_STALE_RE = re.compile(r"(?:.+\.tmp|.+\.json\.bad(?:-\d{8}-\d{6}(?:-\d+)?)?)\Z", re.I)


# ====================================================================== data
@dataclass
class CleanupItem:
    path: str
    size: int = 0
    files: int = 1               # files inside (1 for a plain file)
    is_dir: bool = False


@dataclass
class CleanupCategory:
    key: str
    label: str
    items: list[CleanupItem] = field(default_factory=list)
    note: str = ""               # why the category is empty / skipped ("正在更新内核…")

    @property
    def bytes(self) -> int:
        return sum(i.size for i in self.items)

    @property
    def files(self) -> int:
        return sum(i.files for i in self.items)


@dataclass
class CleanupPlan:
    download_root: str
    app_dir: str
    categories: list[CleanupCategory] = field(default_factory=list)
    scanned_at: float = 0.0
    bt_dirs: list[str] = field(default_factory=list)       # v0.14: BT folders besides <download root>\bt

    def get(self, key: str) -> Optional[CleanupCategory]:
        return next((c for c in self.categories if c.key == key), None)

    @property
    def total_bytes(self) -> int:
        return sum(c.bytes for c in self.categories)

    @property
    def total_files(self) -> int:
        return sum(c.files for c in self.categories)


@dataclass
class CleanupResult:
    freed_bytes: int = 0
    removed: int = 0             # files removed
    errors: list[str] = field(default_factory=list)


def human_size(n: float) -> str:
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"


# ====================================================================== helpers
def _stat(p: Path):
    try:
        return p.stat()
    except OSError:
        return None


def _dir_item(d: Path) -> CleanupItem:
    size = files = 0
    for dirpath, _dirs, names in os.walk(d):
        for n in names:
            st = _stat(Path(dirpath) / n)
            if st is not None:
                size += st.st_size
                files += 1
    return CleanupItem(str(d), size, files, True)


def _file_item(f: Path) -> Optional[CleanupItem]:
    st = _stat(f)
    return CleanupItem(str(f), st.st_size, 1, False) if st is not None else None


def is_part_file(name: str) -> bool:
    """True for a temp / resume file name (see :data:`PART_SUFFIXES`; yt-dlp fragments ``*.part-Frag3``; v0.14 review:
    native YouTube streams before their merge end in ``.ogstream``). A media title can itself end in ``.f137``;
    that suffix alone must never hide or delete a completed file or invalidate an old deletion record."""
    low = os.path.basename(str(name)).lower()
    return low.endswith(PART_SUFFIXES) or _FRAG_RE.search(low) is not None


def _youtube_tmp(path: Path, root: Path) -> bool:
    """Only files inside YouTube's reserved fallback temp directory, never media whose title resembles a format."""
    try:
        parts = path.relative_to(root).parts
        return (len(parts) >= 4 and parts[0].lower() == "youtube"
                and any(p.lower() == ".ogtmp" for p in parts[2:-1]))
    except ValueError:
        return False


def _is_inside(base: Path, target: Path) -> bool:
    try:
        b = os.path.normcase(os.path.realpath(str(base)))
        t = os.path.normcase(os.path.realpath(str(target)))
        return t != b and os.path.commonpath([b, t]) == b
    except (ValueError, OSError):
        return False


def _same_path(a: Path, b: Path) -> bool:
    try:
        return os.path.normcase(os.path.realpath(str(a))) == os.path.normcase(os.path.realpath(str(b)))
    except (ValueError, OSError):
        return False


def _is_child(base: Path, target: Path) -> bool:
    """``target`` is directly inside ``base`` (one level)."""
    return _is_inside(base, target) and _same_path(target.parent, base)


def _in_bt(folders: list, target: Path) -> bool:
    """``target`` is one of the BT ``folders`` or inside one."""
    return any(_same_path(f, target) or _is_inside(f, target) for f in folders)


def _update_running() -> bool:
    """True while ``updater.apply_updates`` holds its process-wide lock (never delete under its feet)."""
    try:
        from . import updater

        lock = getattr(updater, "_apply_lock", None)
        return bool(lock is not None and lock.locked())
    except Exception:  # noqa: BLE001
        return False


def _active_extractor_dirs(ext: Path) -> set[str]:
    """Directory names current.json points at (``dir`` of every package, whatever its status, plus the
    recorded ``previous`` so a rollback stays possible).  Unreadable record -> empty set (then every
    versioned dir older than the grace period is a candidate, exactly like the updater's own prune)."""
    out: set[str] = set()
    try:
        rec = json.loads((ext / "current.json").read_text("utf-8"))
    except (OSError, ValueError):
        return out
    if not isinstance(rec, dict):
        return out
    for e in rec.values():
        if isinstance(e, dict):
            if e.get("dir"):
                out.add(str(e["dir"]))
            prev = e.get("previous")
            if isinstance(prev, dict) and prev.get("dir"):
                out.add(str(prev["dir"]))
    return out


# ====================================================================== scan
def scan(download_root: os.PathLike | str, app_dir: os.PathLike | str, now: Optional[float] = None,
         exclude_dirs: Iterable[os.PathLike | str] = (), stop: Optional[Callable[[], bool]] = None,
         bt_dirs: Iterable[os.PathLike | str] = ()) -> CleanupPlan:
    """Build the plan (nothing is deleted).  Both roots may be missing; categories are then empty.

    ``stop``: optional callable polled once per directory of the download-root walk (the maintenance
    dialog's cancel flag); when it returns True the walk ends early and the partial plan is returned.

    ``exclude_dirs``: folders whose ``.part`` files must stay however old (audit C3) -- the maintenance
    dialog passes the ``folder`` of every unfinished task (PAUSED / queued / window-gated), so the resume
    point the README promises survives a 清理 even when the task has been waiting for more than
    :data:`PART_AGE_DAYS`.  Matching is by folder (sub-folders included).

    ``bt_dirs`` (v0.14): the folders that hold BT downloads besides ``<download root>\\bt`` (never walked, whatever they
    are): the bt_dir setting and the roots torrents are pinned to (``Settings.bt_skip_dirs``).  Never walked either,
    and the plan keeps them, so ``apply`` refuses their files too.  A BT folder that holds the download root (D:\\ for
    D:\\COZONE) is left out: it would shut out every file of the root."""
    now = time.time() if now is None else now
    root = Path(download_root) if download_root else None
    app = Path(app_dir)
    plan = CleanupPlan(str(root or ""), str(app), [], now,
                       [str(d) for d in bt_dirs if d and not (root is not None and _in_bt([Path(d)], root))])
    excluded = [Path(d) for d in exclude_dirs if d]
    # (the walk meets only those inside the root; <root>\bt goes by its name, and apply checks every file anyway)
    bt_kept = [Path(d) for d in plan.bt_dirs
               if root is not None and _is_inside(root, Path(d)) and not _in_bt([root / BT_FOLDER], Path(d))]

    def _excluded(d: Path) -> bool:
        return any(_is_inside(x, d) or _same_path(x, d) for x in excluded)

    # ---- thumbs
    cat = CleanupCategory("thumbs", LABELS["thumbs"])
    thumbs = app / "thumbs"
    if thumbs.is_dir():
        for f in thumbs.iterdir():
            it = _file_item(f) if f.is_file() else None
            if it is not None:
                cat.items.append(it)
    plan.categories.append(cat)

    # ---- stale .part / sidecars / DASH temps under the download root
    cat = CleanupCategory("parts", LABELS["parts"])
    cutoff = now - PART_AGE_DAYS * 86400
    if root is not None and root.is_dir():
        for dirpath, dirnames, filenames in os.walk(root):
            if stop is not None and stop():
                dirnames[:] = []
                break
            top = dirpath == str(root)
            dirnames[:] = [d for d in dirnames
                           if (not d.startswith(".") or _youtube_tmp(Path(dirpath) / d / "_", root))
                           and not (top and d.lower() == BT_FOLDER)
                           and not (bt_kept and _in_bt(bt_kept, Path(dirpath) / d))]
            if excluded and _excluded(Path(dirpath)):
                continue                     # an unfinished task downloads here: keep its resume point
            names = set(filenames)
            for name in filenames:
                f = Path(dirpath) / name
                if not is_part_file(name) and not _youtube_tmp(f, root):
                    continue
                st = _stat(f)
                if st is None:
                    continue
                newest = st.st_mtime
                low = name.lower()
                if low.endswith(".part.json"):
                    sib = _stat(Path(dirpath) / name[:-5]) if name[:-5] in names else None
                elif low.endswith(".part"):
                    sib = _stat(Path(dirpath) / (name + ".json")) if (name + ".json") in names else None
                else:
                    sib = None
                if sib is not None:
                    newest = max(newest, sib.st_mtime)
                if newest < cutoff:
                    cat.items.append(CleanupItem(str(f), st.st_size, 1, False))
    else:
        cat.note = "下载目录不存在" if root is not None else ""
    plan.categories.append(cat)

    # ---- probe_tmp
    cat = CleanupCategory("probe_tmp", LABELS["probe_tmp"])
    probe = app / "probe_tmp"
    if probe.is_dir():
        it = _dir_item(probe)
        if it.files:
            cat.items.append(it)
    plan.categories.append(cat)

    # ---- old logs
    cat = CleanupCategory("old_logs", LABELS["old_logs"])
    logs = app / "logs"
    cutoff = now - LOG_AGE_DAYS * 86400
    if logs.is_dir():
        for d in sorted(logs.iterdir()):
            if d.is_dir():
                st = _stat(d)
                old = st is not None and st.st_mtime < cutoff
                try:
                    old = old or time.mktime(time.strptime(d.name, "%Y-%m-%d")) + 86400 < cutoff
                except ValueError:
                    pass
                if old:
                    cat.items.append(_dir_item(d))
            elif d.is_file() and _ROTATED_LOG_RE.match(d.name):
                it = _file_item(d)
                if it is not None:
                    cat.items.append(it)
    plan.categories.append(cat)

    # ---- retired extractor versions
    cat = CleanupCategory("old_extractors", LABELS["old_extractors"])
    ext = app / "extractors"
    if _update_running():
        cat.note = "正在更新内核，本次跳过"
    elif ext.is_dir():
        try:
            from .updater import PRUNE_GRACE
        except Exception:  # noqa: BLE001
            PRUNE_GRACE = 3600
        keep = _active_extractor_dirs(ext)
        cutoff = now - PRUNE_GRACE
        for d in sorted(ext.iterdir()):
            if not d.is_dir() or not _is_inside(ext, d):
                continue
            st = _stat(d)
            if st is None or st.st_mtime >= cutoff:
                continue
            if _EXTRACTOR_DIR_RE.match(d.name) and d.name not in keep:
                cat.items.append(_dir_item(d))
            elif d.name == "tmp":
                for f in d.iterdir():
                    fst = _stat(f)
                    if f.is_file() and fst is not None and fst.st_mtime < cutoff:
                        cat.items.append(CleanupItem(str(f), fst.st_size, 1, False))
    plan.categories.append(cat)

    # ---- old diagnostics bundles
    cat = CleanupCategory("old_diagnostics", LABELS["old_diagnostics"])
    diag = app / "diagnostics"
    cutoff = now - DIAG_AGE_DAYS * 86400
    if diag.is_dir():
        for f in sorted(diag.iterdir()):
            st = _stat(f)
            if f.is_file() and f.suffix.lower() == ".zip" and st is not None and st.st_mtime < cutoff:
                cat.items.append(CleanupItem(str(f), st.st_size, 1, False))
    plan.categories.append(cat)

    # ---- settings.json.bad (v0.17: and settings.json.bad-<time>)
    cat = CleanupCategory("settings_bad", LABELS["settings_bad"])
    try:
        names = sorted(f.name for f in app.iterdir() if _SETTINGS_BAD_RE.match(f.name)) if app.is_dir() else []
    except OSError:
        names = []
    for name in names:
        bad = app / name
        it = _file_item(bad) if bad.is_file() else None
        if it is not None:
            cat.items.append(it)
    plan.categories.append(cat)
    cat = CleanupCategory("config_files", LABELS["config_files"])
    try:
        files = list(app.iterdir()) if app.is_dir() else []
    except OSError:
        files = []
    for path in files:
        if not path.is_file() or not _CONFIG_STALE_RE.fullmatch(path.name) or _SETTINGS_BAD_RE.fullmatch(path.name):
            continue
        st = _stat(path)
        if st is not None and st.st_mtime < now - 86400:
            item = _file_item(path)
            if item is not None:
                cat.items.append(item)
    plan.categories.append(cat)
    return plan


# ====================================================================== apply
def _category_allows(plan: CleanupPlan, item: CleanupItem, key: str) -> bool:
    """The white-list rule of one category (audit C2): exactly the shapes ``scan`` produces."""
    p = Path(item.path)
    app = Path(plan.app_dir)
    name = p.name.lower()
    if key == "parts":
        bt = Path(plan.download_root) / BT_FOLDER if plan.download_root else None
        return (bool(plan.download_root) and _is_inside(Path(plan.download_root), p)
                and not item.is_dir and (is_part_file(p.name) or _youtube_tmp(p, Path(plan.download_root)))
                and not _is_inside(bt, p)
                and not _in_bt([Path(d) for d in (plan.bt_dirs or ()) if d], p))
    if key == "thumbs":
        return not item.is_dir and _is_child(app / "thumbs", p)
    if key == "probe_tmp":
        return _same_path(app / "probe_tmp", p) or _is_inside(app / "probe_tmp", p)
    if key == "old_logs":
        if item.is_dir:
            return _is_child(app / "logs", p) and name not in ("", ".", "..")
        return _is_child(app / "logs", p) and _ROTATED_LOG_RE.match(p.name) is not None
    if key == "old_extractors":
        ext = app / "extractors"
        if item.is_dir:
            return _is_child(ext, p) and _EXTRACTOR_DIR_RE.match(p.name) is not None
        return _is_child(ext / "tmp", p)
    if key == "old_diagnostics":
        return not item.is_dir and _is_child(app / "diagnostics", p) and name.endswith(".zip")
    if key == "settings_bad":
        return not item.is_dir and _is_child(app, p) and _SETTINGS_BAD_RE.match(p.name) is not None
    if key == "config_files":
        st = _stat(p)
        return (not item.is_dir and _is_child(app, p) and not _SETTINGS_BAD_RE.fullmatch(p.name)
                and _CONFIG_STALE_RE.fullmatch(p.name) is not None
                and st is not None and st.st_mtime < time.time() - 86400)
    return False


def _allowed(plan: CleanupPlan, item: CleanupItem, key: Optional[str] = None) -> Optional[str]:
    """None when ``item`` may be removed as part of category ``key``, else the reason it may not.

    Defence in depth against a stale or hand-built plan: a *white-list* per category (only the paths
    ``scan`` itself would list -- ``thumbs/*``, ``probe_tmp``, ``logs/<day>`` and ``app.log.N``,
    ``extractors/<gallery_dl|yt_dlp>-*`` and ``extractors/tmp/*``, ``diagnostics/*.zip``,
    ``settings.json.bad``, temp files under the download root).  Everything else in the app dir --
    ``cookies/*.txt``, ``library.db`` and its ``-wal`` / ``-shm``, ``tasks_archive.jsonl``,
    ``extractors/current.json`` ... -- is refused by construction, not by a black list.  ``key`` None
    (= any category) is for callers that only hold an item."""
    p = Path(item.path)
    app = Path(plan.app_dir)
    keys = [key] if key is not None else ORDER
    if any(_category_allows(plan, item, k) for k in keys):
        # re-read current.json NOW (audit C1): between scan and apply the record may have made a listed
        # directory active again (rollback / re-install of the same version); deleting it would strand the
        # updater's bootstrap on a missing dir and silently fall back to the bundled version
        if item.is_dir and _is_child(app / "extractors", p) and p.name in _active_extractor_dirs(app / "extractors"):
            return "已重新成为当前 / 上一版本内核"
        return None
    if _is_inside(app, p) or _same_path(app, p):
        return "不属于可清理的类别（程序数据目录中只删除缓存、日志、旧内核、旧诊断包）"
    if plan.download_root and (_is_inside(Path(plan.download_root), p) or _same_path(Path(plan.download_root), p)):
        return "下载目录中只清理 .part / DASH 临时文件"
    return "不在下载目录或程序数据目录内"


def _remove_file(p: Path, res: CleanupResult, size: int) -> bool:
    try:
        os.remove(p)
    except FileNotFoundError:
        return False
    except OSError as e:                     # PermissionError (in use) included
        res.errors.append(f"{p.name}: {e.strerror or type(e).__name__}")
        return False
    res.removed += 1
    res.freed_bytes += size
    return True


def _remove_tree(d: Path, res: CleanupResult) -> None:
    for dirpath, dirnames, filenames in os.walk(d, topdown=False):
        for n in filenames:
            f = Path(dirpath) / n
            st = _stat(f)
            _remove_file(f, res, st.st_size if st is not None else 0)
        for n in dirnames:
            try:
                os.rmdir(Path(dirpath) / n)
            except OSError:
                pass                         # a file inside could not be removed: keep the folder
    try:
        os.rmdir(d)
    except OSError:
        pass


def apply(plan: CleanupPlan, categories: Iterable[str]) -> CleanupResult:
    """Remove the items of the given category keys.  Per-file errors are collected, never raised."""
    res = CleanupResult()
    wanted = [k for k in categories if plan.get(k) is not None]
    if "old_extractors" in wanted and _update_running():
        res.errors.append("正在更新内核，已跳过「内核旧版本」")
        wanted.remove("old_extractors")
    for key in wanted:
        cat = plan.get(key)
        for item in list(cat.items):
            why = _allowed(plan, item, key)          # white list + live current.json check (C1 / C2)
            if why is not None:
                res.errors.append(f"{Path(item.path).name}: 已跳过（{why}）")
                continue
            p = Path(item.path)
            if item.is_dir:
                if p.is_dir():
                    _remove_tree(p, res)
            elif p.is_file():
                _remove_file(p, res, item.size)
        if key == "probe_tmp":
            shutil.rmtree(Path(plan.app_dir) / "probe_tmp", ignore_errors=True)
    return res


__all__ = ["CleanupItem", "CleanupCategory", "CleanupPlan", "CleanupResult", "scan", "apply", "human_size",
           "is_part_file", "LABELS", "ORDER", "PART_AGE_DAYS", "LOG_AGE_DAYS", "DIAG_AGE_DAYS", "PART_SUFFIXES"]
