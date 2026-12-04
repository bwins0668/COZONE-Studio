"""Folders that move, with the library following (v0.12).  No Qt, no network.

* :func:`rename_folder` - 「文件夹改名…」 (the library window) and 修改链接 (the subscriptions window): one folder
  renamed on the same drive; the library rows follow in one transaction after a backup.  ``.og_deleted.txt`` /
  ``.og_incomplete`` / ``.og_done.txt`` / ``.og_account`` live inside the folder and only record names, so they
  move with it.  Refused - nothing changed - while a running task of that platform has no folder yet or writes
  inside it, when the target exists, when the drives differ (media never cross drives), when a resulting path
  would reach 260 characters (long paths are off on this machine) or when an author folder would get one of the
  engines' fallback names (未知UP主 / 其他 / 番剧 / 收藏夹: never found by id, the next update would start anew).
* :func:`plan_root_move` / :func:`apply_root_move` - the download directory was changed in 设置 and the author
  folders were already moved there by hand: the library rows of every author folder that exists at the new place
  are rewritten in one transaction (after a backup); the others stay as they were and are listed.  Nothing on disk
  is touched.  The new place may also be inside the old one, or a folder above it.
* :func:`running_tasks` - ``(platform, folder or "")`` of every RUNNING task, what both callers pass as ``running``.

Not rewritten (they hold old paths for information only): the ``folder`` of finished tasks in the task list.
Thumbnails are keyed by path: ``gui.thumbs.rename_cached`` follows the moves (the GUI calls it).

v0.17 (contract C3): ``platform_of`` / ``_is_platform_folder`` / ``busy_reason`` / ``rename_folder`` take ``root`` (the
download dir).  A platform folder added since v0.17 (``sites``, ``bluesky``: ``models.NEW_FOLDERS``) is one only
right below ``root``; without ``root`` it never is, and every answer is v0.16's.
"""
from __future__ import annotations

import os
import re
import sqlite3
from dataclasses import dataclass, field
from typing import Callable, Optional

from . import platforms as _registry
from .events import plain_path
from .models import LIBRARY_PLATFORMS, NEW_FOLDERS, PLATFORM_LABELS, Platform, platform_folder_of
from .subscriptions import FALLBACK_AUTHORS
from .task_state import RUNNING

RENAME_NOT_READY = "文件夹改名功能尚未完成"     # (the v0.12 contract stub's answer; no longer returned)
MAX_PATH = 260                                  # a resulting path this long is refused
# v0.14: the platform folders (models.LIBRARY_PLATFORMS: youtube too, never bt), not the enum; which one a folder is
# in: models.platform_folder_of (x\youtube\<sub> stays X's author 「youtube」, as in v0.13)
PLATFORMS = LIBRARY_PLATFORMS
_OLD_PLATFORMS = frozenset(p.key for p in _registry.REGISTRY if p.library and p.since == 13)     # (the 8 of v0.13)
# v0.17: what v0.16 called PLATFORMS (a folder of these names is judged without the download dir)
_SITES = Platform.SITES.value
_V016_PLATFORMS = tuple(p for p in LIBRARY_PLATFORMS if p not in NEW_FOLDERS)
# folders named after the handle (no .og_account); v0.17: the new platforms that name them so follow
HANDLE_PLATFORMS = ("x", "tiktok", "instagram", "threads") + tuple(
    p.key for p in _registry.REGISTRY if p.since >= 17 and p.folders == "handle")
WHY_SITES_RENAME = "其他网站的文件夹暂不支持改名"     # v0.17: a folder inside <下载目录>\sites
HANDLE_NOTE = "下次更新会按账号名新建文件夹，把这个账号的作品重新下载一遍（包括已删除的）"
# the author folders a changed download directory does not have: their next downloads start anew there
REDOWNLOAD_NOTE = ("这些作者以后在新的下载目录里下载时会新建文件夹，订阅更新会把作品全部重新下载一遍（包括已删除的）："
                   "请把它们也搬过去，或者把下载目录改回去")
REDOWNLOAD_SHORT = "它们的订阅会在新目录里重新下载全部作品，请把它们也搬过去或把下载目录改回去"
_BAD_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]|^(con|prn|aux|nul|com[1-9]|lpt[1-9])(\..*)?$', re.I)


def _norm(p) -> str:
    return os.path.normpath(os.path.abspath(str(p)))


def _key(p: str) -> str:
    return os.path.normcase(p)


def _inside(path: str, folder: str) -> bool:
    """``path`` is ``folder`` or below it (both normalised)."""
    a, b = _key(path), _key(folder)
    return a == b or a.startswith(b.rstrip("\\/") + os.sep)


def _new_platform_above(folder, root) -> str:
    """v0.17: the platform folder added since v0.17 (sites / bluesky) that ``folder`` is inside, as ``root`` (the
    download dir) says: the first level below it; '' without ``root`` or when ``folder`` is not inside one."""
    if not root:
        return ""
    p = platform_folder_of(_norm(folder).split(os.sep)[:-1], root)
    return p if p in NEW_FOLDERS else ""


def _platforms_above(folder, root=None) -> list[str]:
    """The platform folder names among the path components above ``folder``, nearest first (v0.17: the names v0.16
    knew; with ``root`` also the new platform folder ``folder`` is inside, last)."""
    above = [p.lower() for p in reversed(_norm(folder).split(os.sep)[:-1]) if p.lower() in _V016_PLATFORMS]
    new = _new_platform_above(folder, root)
    return above + [new] if new else above


def platform_of(folder, root=None) -> str:
    """The platform a download folder belongs to: the nearest path component above it that is a platform's folder
    name ('' when none is).  v0.14: ``models.platform_folder_of`` (youtube only below none of the other 8); a folder
    named like one of the 8 with none of them above is that platform's own folder ('') as in v0.13, also when a
    folder named youtube holds the download dir (D:\\youtube\\dl\\x).  v0.17 ``root`` (the download dir): a folder
    inside ``<root>\\sites`` / ``<root>\\bluesky`` belongs to that platform, whatever it is called."""
    new = _new_platform_above(folder, root)
    if new:
        return new
    parts = _norm(folder).split(os.sep)
    if parts[-1].lower() in _OLD_PLATFORMS and not any(p.lower() in _OLD_PLATFORMS for p in parts[:-1]):
        return ""
    return platform_folder_of(parts[:-1])


def _is_platform_folder(folder, root=None) -> bool:
    """``folder`` is a platform's own folder: a platform's name that no platform folder above makes an author's.
    v0.17: ``<root>\\sites`` / ``<root>\\bluesky`` are, when ``root`` (the download dir) is given - and nothing inside
    them is, whatever it is called."""
    if _new_platform_above(folder, root):
        return False
    name = os.path.basename(_norm(folder)).lower()
    return name in PLATFORMS and platform_folder_of(_norm(folder).split(os.sep), root) == name


def _platform_label(p: str) -> str:
    try:
        return PLATFORM_LABELS[Platform(p)]
    except (ValueError, KeyError):
        return p or "未知平台"


def busy_reason(folder, running: Optional[Callable[[], list]], root=None) -> str:
    """Why ``folder`` cannot be renamed now ('' = it can): a running task writes inside it, or a running task of
    its platform has not saved a file yet (its folder is not known).  v0.17 ``root``: the download dir (a folder
    inside ``<root>\\sites`` / ``<root>\\bluesky`` waits for that platform's tasks too)."""
    if running is None:
        return ""
    try:
        tasks = list(running() or ())
    except Exception:  # noqa: BLE001 - when in doubt, wait
        return "无法确认下载任务的状态，请稍后再试"
    plats = _platforms_above(folder, root)       # (all of them: an author may be called 「x」 too)
    for p, f in tasks:
        p, f = str(p or "").lower(), plain_path(str(f or ""))
        if f:
            if _inside(_norm(f), _norm(folder)):
                return "有下载任务正在往这个文件夹里保存文件，请等它结束后再改名"
        elif not p or not plats or p in plats:
            label = _platform_label(p or (plats[0] if plats else ""))
            return f"有{label}的下载任务正在运行（还不知道它会保存到哪个文件夹），请等它结束后再改名"
    return ""


def _longest_after(old: str, new: str) -> int:
    """The longest path inside ``old`` once it is called ``new``."""
    longest = len(new)
    for dirpath, dirnames, filenames in os.walk(old):
        base = len(new) + len(dirpath) - len(old)
        for n in dirnames + filenames:
            longest = max(longest, base + 1 + len(n))
    return longest


def _stored_prefixes(lib, folder: str) -> list[str]:
    """How the library spells ``folder`` (stored paths keep the case they were written with)."""
    if lib is None:
        return []
    want = _key(folder)
    out: dict[str, None] = {}
    for f in lib.folder_posts():
        k = _key(f)
        if k == want or k.startswith(want + os.sep):
            out.setdefault(f[:len(folder)], None)
    return list(out)


def _os_reason(e: OSError) -> str:
    w = getattr(e, "winerror", None)
    if w == 32:
        return "文件夹里有文件正被其他程序使用"
    if w == 5 or isinstance(e, PermissionError):
        return "没有权限，或文件夹里有文件正被打开"
    if w in (183, 80) or isinstance(e, FileExistsError):
        return "目标已存在"
    if w == 17:
        return "不能移到另一个磁盘"
    return f"{type(e).__name__}: {e}"


def rename_folder(lib, old_dir, new_dir,
                  running: Optional[Callable[[], list[tuple[str, str]]]] = None,
                  prepare: Optional[Callable[[str], object]] = None, root=None) -> tuple[bool, str]:
    """Rename the download folder ``old_dir`` to ``new_dir`` (same drive) together with the library ``lib``
    (``core.library.Library`` or None).  ``running()``: what :func:`running_tasks` returns, for the busy check.
    ``prepare(new folder)``: called once the folder and the library are renamed (「文件夹改名…」 records the account of
    a folder not marked yet there).  Returns ``(ok, message)``; a refused / failed rename changes nothing (``message``
    says why) and never calls ``prepare`` (final review folders-5: it used to be called before the rename).
    v0.17 ``root``: the download dir (the GUI passes ``settings.out_dir``), so ``<root>\\sites`` / ``<root>\\bluesky``
    count as platform folders; without it every answer is v0.16's."""
    try:
        raw = os.path.basename(str(new_dir).rstrip("\\/"))         # as typed: abspath() would drop trailing dots
        old, new = _norm(old_dir), _norm(new_dir)
    except (TypeError, ValueError):
        return False, "文件夹路径无效"
    name = os.path.basename(new)
    if not os.path.isdir(old):
        return False, f"文件夹不存在：{old}"
    if old == new:
        return False, "新名字和原来的一样"
    if not raw or _BAD_NAME.search(raw) or raw != raw.strip(" .") or raw != name:
        return False, f"「{raw}」不能用作文件夹名"
    if name in FALLBACK_AUTHORS and _is_platform_folder(os.path.dirname(new), root):
        # (the engines never look for an author by id in a folder of that name: the next update would start anew)
        return False, f"「{name}」是程序自己用的文件夹名，请换一个名字"
    if (os.path.basename(old).lower() in _V016_PLATFORMS and not platform_of(old, root)) \
            or (root and os.path.basename(old).lower() in NEW_FOLDERS and _is_platform_folder(old, root)):
        return False, "平台文件夹不能改名"
    if root and _new_platform_above(old, root) == _SITES:
        site_root = _norm(os.path.join(str(root), "sites"))
        relative = os.path.relpath(old, site_root).split(os.sep)
        if len(relative) != 2 or relative[0] in (".", "..") or os.path.dirname(old) != os.path.dirname(new):
            return False, WHY_SITES_RENAME
    if _key(os.path.splitdrive(old)[0]) != _key(os.path.splitdrive(new)[0]):
        return False, "只能在同一个磁盘里改名（不会把文件搬到另一个磁盘）"
    case_only = _key(old) == _key(new)                         # 「nasa」 -> 「NASA」
    if not case_only and _inside(new, old):
        return False, "不能把文件夹移到它自己里面"
    if not os.path.isdir(os.path.dirname(new)):
        return False, f"目标位置不存在：{os.path.dirname(new)}"
    if not case_only and os.path.lexists(new):
        return False, f"目标文件夹已存在：{name}"
    why = busy_reason(old, running, root)
    if why:
        return False, why
    try:
        longest = _longest_after(old, new)
    except OSError as e:
        return False, f"无法读取文件夹内容（{_os_reason(e)}）"
    if longest >= MAX_PATH:
        return False, f"改名后最长的路径有 {longest} 个字符（不能达到 {MAX_PATH}），请换一个短一点的名字"
    stored = _stored_prefixes(lib, old)
    if stored:
        try:
            lib.backup()
        except (OSError, sqlite3.Error) as e:
            return False, f"无法备份资料库（{e}），没有做任何改动"
    try:
        os.rename(old, new)
    except OSError as e:
        return False, f"改名失败：{_os_reason(e)}"
    try:
        r = lib.move_folders([(s, new) for s in stored], rename_author=True) if stored else {"posts": 0}
    except Exception as e:  # noqa: BLE001 - the folder goes back, the index is untouched (one transaction)
        try:
            os.rename(new, old)
        except OSError:
            return False, (f"资料库没能跟着改（{type(e).__name__}）；文件夹已经改名为「{name}」，"
                           "请在「已下载内容」里点「重建索引」")
        return False, f"资料库没能跟着改（{type(e).__name__}: {e}），文件夹已改回原名"
    if prepare is not None:
        try:
            prepare(new)
        except Exception:  # noqa: BLE001 - a help for the next update, never a reason to undo the rename
            pass
    tail = f"，资料库里 {r['posts']} 个作品跟着改好了" if r.get("posts") else ""
    return True, f"已把文件夹「{os.path.basename(old)}」改名为「{name}」{tail}"


# ====================================================================== the download directory moved
@dataclass
class RootMove:
    """What :func:`apply_root_move` would do: ``moves`` = ``(old author folder as stored, new author folder,
    posts)``; ``missing`` = ``(author folder, posts)`` not found at the new place (kept); ``blocked`` = ``(author
    folder, posts, reason)`` found there but not rewritten; ``indexed_there`` = posts the library already has under
    the new place (下载目录 changed back to where the library is, e.g. after a test on a USB stick)."""
    old_root: str
    new_root: str
    moves: list = field(default_factory=list)
    missing: list = field(default_factory=list)
    blocked: list = field(default_factory=list)
    indexed_there: int = 0

    @property
    def posts(self) -> int:
        return sum(m[2] for m in self.moves)


def plan_root_move(lib, old_root, new_root) -> RootMove:
    """Which author folders of the library (``<old_root>/<platform>/<author>``) already exist under ``new_root``.
    Reads only: the library and one ``isdir`` per author folder."""
    old, new = _norm(old_root), _norm(new_root)
    plan = RootMove(old, new)
    if lib is None or _key(old) == _key(new):
        return plan
    nested = _inside(new, old)                   # the new place inside the old one: what is there already moved
    posts: dict[str, int] = {}
    rel: dict[str, tuple[str, str]] = {}
    folders = lib.folder_posts()
    indexed: set[str] = set()                    # every stored folder and the folders above it
    for f in folders:
        k = _key(f)
        while k not in indexed:
            indexed.add(k)
            up = os.path.dirname(k)
            if up == k:
                break
            k = up
    for f, n in folders.items():
        if os.path.isabs(f) and _inside(f, new):
            here = f[len(new):].strip("\\/").split(os.sep)          # <platform>/<author>/... right at the new place
            if len(here) >= 2 and here[0].lower() in PLATFORMS:
                plan.indexed_there += int(n)
        # (the new place may also be a folder above the old one: then every old folder is inside it too)
        if not os.path.isabs(f) or not _inside(f, old) or (nested and _inside(f, new)):
            continue
        parts = f[len(old):].strip("\\/").split(os.sep)
        if len(parts) < 2:
            continue
        a = os.path.join(f[:len(old)], parts[0], parts[1])
        posts[a] = posts.get(a, 0) + int(n)
        rel[a] = (parts[0], parts[1])
    for a in sorted(posts):
        b = os.path.join(new, *rel[a])
        if not os.path.isdir(b):
            plan.missing.append((a, posts[a]))
        elif _key(b) in indexed:
            plan.blocked.append((a, posts[a], "新位置已有这个文件夹的索引记录"))
        elif lib.longest_path_under(a) - len(a) + len(b) >= MAX_PATH:
            plan.blocked.append((a, posts[a], f"路径会达到 {MAX_PATH} 个字符"))
        else:
            plan.moves.append((a, b, posts[a]))
    return plan


def _names(rows, n: int = 8) -> str:
    out = "、".join(f"{os.path.basename(os.path.dirname(r[0]))}/{os.path.basename(r[0])}" for r in rows[:n])
    return out + (f" 等 {len(rows)} 个" if len(rows) > n else "")


def describe_root_move(plan: RootMove) -> str:
    """The question for the user (Chinese)."""
    text = (f"新的下载目录里已经有 {len(plan.moves)} 个作者文件夹（资料库里共 {plan.posts} 个作品）。\n\n"
            "把资料库改到新位置？收藏（★）、标签、「新」和下载时间都会保留；不移动任何文件，"
            "改写前会先备份资料库。")
    if plan.missing:
        text += f"\n\n新目录里没有的作者文件夹保持原样：{_names(plan.missing)}。\n{REDOWNLOAD_NOTE}。"
    if plan.blocked:
        text += f"\n\n不会改写：{_names(plan.blocked)}（{plan.blocked[0][2]}）"
    return text


def describe_missing(plan: RootMove) -> str:
    """The warning when the new download directory has none of the library's author folders (Chinese)."""
    n = len(plan.missing)
    names = _names(plan.missing)                      # (more than 8: it ends with 「等 N 个」 itself)
    return f"新的下载目录里没有资料库里的作者文件夹（{names if n > 8 else f'{n} 个：{names}'}）。{REDOWNLOAD_NOTE}。"


def apply_root_move(lib, plan: RootMove, backup: bool = True) -> tuple[bool, str, dict]:
    """Rewrite the library rows of ``plan.moves`` in one transaction (after a backup).  Returns ``(ok, message,
    {"posts", "files", "backup"})``; on failure the library is unchanged."""
    if lib is None or not plan.moves:
        return False, "没有需要改写的作者文件夹，资料库保持原样", {}
    bak = ""
    if backup:
        try:
            bak = str(lib.backup())
        except (OSError, sqlite3.Error) as e:
            return False, f"无法备份资料库（{e}），资料库保持原样", {}
    try:
        r = lib.move_folders([(a, b) for a, b, _n in plan.moves])
    except Exception as e:  # noqa: BLE001 - one transaction: nothing was written
        return False, f"改写资料库失败（{type(e).__name__}: {e}），资料库保持原样", {"backup": bak}
    msg = f"资料库已改到新位置：{len(plan.moves)} 个作者文件夹，{r['posts']} 个作品"
    if plan.missing:
        msg += f"；没有搬过去的 {len(plan.missing)} 个作者文件夹保持原样：{_names(plan.missing)}（{REDOWNLOAD_SHORT}）"
    if plan.blocked:
        msg += f"；未改写：{_names(plan.blocked)}"
    return True, msg, dict(r, backup=bak)


def running_tasks(sched) -> list[tuple[str, str]]:
    """``(platform, folder)`` of every RUNNING task of ``sched`` (``core.scheduler.Scheduler``), in the queue's
    order; ``folder`` is '' while the task has saved no file yet (the folder is not known).  Never raises."""
    try:
        snap = sched.snapshot()
    except Exception:  # noqa: BLE001 - no scheduler, or one that is shutting down: nothing runs
        return []
    out: list[tuple[str, str]] = []
    for d in snap or ():
        if not isinstance(d, dict) or d.get("status") != RUNNING:
            continue
        spec = d.get("spec") if isinstance(d.get("spec"), dict) else {}
        out.append((str(spec.get("platform") or ""), str(d.get("folder") or "")))
    return out
