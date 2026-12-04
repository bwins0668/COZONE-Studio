"""Author and list folders behind a stable id (v0.12).  No network, no Qt.

Engines save into ``<out_dir>/<platform>/<author>`` (``base.user_dir`` -> :func:`author_folder`) and a list into a
sub-folder of it (:func:`list_folder`).  On 抖音 / B站 / 微博 / 小红书 the folder records the account's stable id in
``.og_account``, so an author who renamed - or whose name could not be read this time - keeps the folder (and with it
the downloaded files, ``.og_done.txt``, ``.og_deleted.txt`` ...) instead of starting a new one.

``account`` (author id) / ``list_id`` (list folder id) per platform:
  * 抖音: the author's ``sec_uid`` / 合集: the mix id
  * B站: the UP主's ``mid`` (收藏夹: its owner's) / "season:<sid>" 合集_, "series:<sid>" 列表_, "fav:<fid>" 收藏_
    (the same text as ``core.router.Route.list_id``)
  * 微博: the ``uid``
  * 小红书: the 24-hex user id
  * YouTube (v0.14): the channel id (UC…) / a playlist: its list id (both case-sensitive)
X / TikTok / Instagram / Threads name their folders after the handle and pass no id.  An empty id means the
engine does not know it: the folder is found by name only, as in v0.11.

``.og_account``: utf-8 text, ``#`` comment lines, then one ``<platform>:<id>`` per line (an author folder) or
``<platform>:list:<list id>`` (a list folder), optionally followed by a TAB and the name it had (the current name
when the folder was claimed; step 3: the folder's own name).  Other lines are ignored.  Rewritten atomically (temp
file + replace).  The name tells an author who renamed from a folder renamed by hand (the log lines differ).

Claim order of :func:`author_folder` (the current-name folder is ``safe_name(user, 60)``, the v0.11 path):
  1. the current-name folder whose ``.og_account`` lists the id;
  2. any author folder of the platform that lists the id (several: the most recently written one); logged
     「作者已改名为 X，继续使用原文件夹 Y」 (the author still has the recorded name: 「作者文件夹已改名为「Y」，按账号
     继续使用」) - this step runs whenever 1 did not hit, also when the current-name folder exists without
     ``.og_account``;
  3. the folder ``spec.folder_hint`` names (its author part: 「作者 / 列表」 is split) when it has no ``.og_account``
     - an author never takes one named after another account's id (``other_id_folder``: after 修改链接 the automatic
     name is the old account's, and such a folder is that account's by its very name);
     a list takes it only when no unmarked folder of the current title exists (v0.11 kept all B站 lists of one UP主
     under one subscription, so its automatic name may be another list's), and - B站 - when it is no folder of
     another list type (合集_ / 列表_ / 收藏_) and holds this list's videos (``owns``, the engine's check; a run that
     listed part of the list only and shares no video with it lists the whole list once to tell - refused, the run
     ends before any folder is taken or made: an ``EngineError`` of ``owns`` passes through); with no such hint and
     no folder of the current title, a B站 合集 takes an
     unmarked 合集_ sub-folder that holds its videos (a 合集 retitled since v0.11: a video is in one 合集 at most - a
     列表 / 收藏夹 shares videos with other lists and never does, and neither is a folder renamed without the prefix;
     a sub-folder the refused whole listing cannot tell is not taken, the others are still looked at);
  4. the current-name folder without ``.og_account``; when there is no current-name folder: the folder named after the
     id without ``.og_account`` (v0.11 named it so when it could not read the nickname: B站 <mid>, 微博 <uid> ...);
  5. the current-name folder listing only other ids: shared, this id is added (same-name accounts share a folder);
  6. a new current-name folder.
3 - 6 write the id - 4 - 6 not when the id stands in for a name that could not be read (the folder named after the
id, an empty name): such a folder stays unmarked, so it never takes the author away from an unmarked v0.11 folder of
the nickname a later run finds (step 4 claims it when there is none).  No id, another platform or a fallback name
(``subscriptions.FALLBACK_AUTHORS``: 未知UP主 / 收藏夹 / 其他 / 番剧; for an author folder also the platform's own
name, 抖音's 「douyin」 placeholder): the v0.11 folder, never marked (step 2 still finds the author's own folder, and
never looks into these).  Any read / write error: the v0.11 folder.  A dry run and ``create=False`` only read: no
``.og_account`` is written, nothing created (``create=False`` may refresh the index below, a dry run writes nothing at
all).
:func:`list_folder` applies the same order to the sub-folders of the author folder, with the list id and the list
part of ``folder_hint``.

「文件夹改名…」 of a folder not marked yet (``gui.library_dialog``): :func:`subscription_keys` - the ids a
subscription's link names for sure - lets the GUI record them in the renamed folder, so it is found by the account
(never a B站 list id: v0.11 keyed every list of one UP主 alike, see ``gui.mw_subscriptions._folder_owners``).

Step 2 reads every ``.og_account`` of the platform once; a per-platform index (``app_dir()/accounts/<hash>.json``:
folder -> ids with the stat of its ``.og_account``) is checked against a fresh stat of each file, so a changed,
copied or removed file is read again and a missing / broken index means a plain scan.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sys
import threading
from pathlib import Path
from typing import Optional

from ..core import durable as _durable
from ..core import platforms as _registry
from ..core.errors import EngineError
from ..core.models import TaskSpec
from ..core.subscriptions import FALLBACK_AUTHORS
from .base import is_dry_run, safe_name

ACCOUNT_FILE = ".og_account"
# v0.17: a platform added since joins by its descriptor (``folders`` 'account'; v0.18: niconico)
ID_PLATFORMS = ("douyin", "bilibili", "weibo", "xiaohongshu", "youtube") + tuple(
    p.key for p in _registry.REGISTRY if p.since >= 17 and p.folders == "account")
HEADER = "# 账号或合集标记（作者改名后仍靠它找到此文件夹，请保留）"
MAX_READ = 64 * 1024                  # a hand-made giant file is cut here
INDEX_VERSION = 1
_KEY = re.compile(r"^[a-z0-9_]+:\S+$")
LIST_PREFIXES = ("合集_", "列表_", "收藏_")       # B站 list folders (bilibili_engine._season / _favlist)
_XHS_ID = re.compile(r"[0-9a-f]{24}")
_YT_CHANNEL = re.compile(r"UC[0-9A-Za-z_-]{22}")
# v0.18: the account ids of a platform added since v0.17 whose folders go by id (its descriptor's ``account_id``)
_NEW_IDS = {p.key: re.compile(p.account_id, re.ASCII) for p in _registry.REGISTRY
            if p.since >= 17 and p.folders == "account" and p.account_id}

_log = logging.getLogger("cozone.accounts")
_lock = threading.RLock()
_mem: dict[str, dict] = {}            # index per platform folder (this process)
_noted: set = set()                   # rename notes already written by this task


# ====================================================================== keys and the .og_account file
def _clean_id(value) -> str:
    s = str(value or "").strip()
    return "" if (not s or len(s) > 200 or any(ch.isspace() for ch in s)) else s


def account_key(platform: str, account) -> str:
    """``<platform>:<id>`` ('' when there is no id or the platform names folders by handle)."""
    p, a = str(platform or "").strip().lower(), _clean_id(account)
    if not a or p not in ID_PLATFORMS:
        return ""
    return f"{p}:{a.lower() if p == 'xiaohongshu' else a}"


def list_key(platform: str, list_id) -> str:
    """``<platform>:list:<list id>`` ('' without an id)."""
    p, i = str(platform or "").strip().lower(), _clean_id(list_id)
    return f"{p}:list:{i}" if (i and p in ID_PLATFORMS) else ""


def subscription_keys(platform: str, kind: str, ident: str, list_id: str = "") -> tuple[str, str]:
    """``(author key, list key)`` a subscription's link names for sure, '' where it names none: the B站 mid / 微博 uid
    when the link carries the number (a 微博 /n/<name> or custom link names no uid: the engine resolves it), an 抖音 /
    小红书 profile's id; the mix id of an 抖音 合集 (which names no author), the list id (``Route.list_id``) of a B站
    合集 / 列表 / 收藏夹.  v0.14: a YouTube /channel/UC… link's channel id (an @handle names none), a playlist's list
    id.  v0.18: the profile of a platform added since v0.17 whose ident is its descriptor's ``account_id``."""
    p, k, i = str(platform or "").strip().lower(), str(kind or ""), str(ident or "").strip()
    author = ""
    if p in ("bilibili", "weibo"):
        author = account_key(p, i) if (i.isascii() and i.isdigit()) else ""
    elif p == "douyin" and k == "profile":
        author = account_key(p, i)
    elif p == "xiaohongshu" and k == "profile" and _XHS_ID.fullmatch(i.lower()):
        author = account_key(p, i)
    elif p == "youtube" and k == "profile" and _YT_CHANNEL.fullmatch(i):
        author = account_key(p, i)
    elif p in _NEW_IDS and k == "profile" and _NEW_IDS[p].fullmatch(i):
        author = account_key(p, i)
    lst = ""
    if k == "collection":
        if p in ("douyin", "youtube"):
            lst = list_key(p, i)
        elif p == "bilibili":
            lst = list_key(p, list_id)
    return author, lst


def parse_keys(text: str) -> frozenset:
    """The keys of an ``.og_account`` text; comments, blank lines and junk are skipped."""
    out = set()
    for line in str(text or "").splitlines():
        s = line.strip().lstrip("﻿")
        if not s or s.startswith("#"):
            continue
        key = s.split("\t", 1)[0].strip()
        if len(key) <= 300 and _KEY.match(key):
            out.add(key)
    return frozenset(out)


def _read_file(f) -> frozenset:
    with open(f, "rb") as fh:
        data = fh.read(MAX_READ)
    return parse_keys(data.decode("utf-8", "replace"))


def folder_keys(folder) -> Optional[frozenset]:
    """The keys recorded in ``folder``: None when there is no such folder, empty when it has no ``.og_account``.
    Raises OSError when the file exists but cannot be read."""
    folder = Path(folder)
    if not folder.is_dir():
        return None
    try:
        return _read_file(folder / ACCOUNT_FILE)
    except FileNotFoundError:
        return frozenset()


def _label(name) -> str:
    """The name as ``.og_account`` stores it after the key (one line, at most 100 characters)."""
    return " ".join(str(name or "").split())[:100]


def recorded_name(folder, key: str) -> str:
    """The name recorded with ``key`` in ``folder/.og_account`` ('' when there is none or it cannot be read)."""
    try:
        with open(Path(folder) / ACCOUNT_FILE, "rb") as fh:
            text = fh.read(MAX_READ).decode("utf-8", "replace")
    except OSError:
        return ""
    for line in text.splitlines():
        k, _tab, name = line.strip().lstrip("﻿").partition("\t")
        if k.strip() == key:
            return name.strip()
    return ""


def add_key(folder, key: str, name: str = "") -> bool:
    """Record ``key`` in ``folder/.og_account`` (the lines already there are kept).  False when it cannot be
    written; never raises."""
    folder = Path(folder)
    f = folder / ACCOUNT_FILE
    kept: list[str] = []
    try:
        try:
            with open(f, "rb") as fh:
                old = fh.read(MAX_READ).decode("utf-8", "replace")
        except FileNotFoundError:
            old = ""
        for line in old.splitlines():
            s = line.strip().lstrip("﻿")
            if s and not s.startswith("#") and parse_keys(s):
                if parse_keys(s) == {key}:
                    return True                          # already there
                kept.append(s)
        label = _label(name)
        text = HEADER + "\n" + "".join(k + "\n" for k in kept) + key + (f"\t{label}" if label else "") + "\n"
        tmp = folder / f"{ACCOUNT_FILE}.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            tmp.write_text(text, "utf-8", newline="\n")
            _durable.fsync_replace(tmp, f)           # v0.17: on the disk before the replace (a power cut)
        finally:
            try:
                tmp.unlink()
            except OSError:
                pass
        return True
    except (OSError, ValueError):
        return False


# ====================================================================== the per-platform index
def _norm(p) -> str:
    return os.path.normcase(os.path.abspath(str(p)))


def _index_file(plat_dir: Path) -> Path:
    from ..core import settings

    h = hashlib.sha1(_norm(plat_dir).encode("utf-8", "surrogatepass")).hexdigest()[:20]
    return settings.app_dir() / "accounts" / f"{h}.json"


def _load_index(plat_dir: Path) -> tuple[dict, bool]:
    """``({folder name: ((mtime_ns, size), keys)}, saved)`` - this process's copy, else the file ({} when missing /
    broken); ``saved``: the file holds the same."""
    hit = _mem.get(_norm(plat_dir))
    if hit is not None:
        return hit
    try:
        d = json.loads(_index_file(plat_dir).read_text("utf-8"))
        if d.get("v") != INDEX_VERSION or _norm(d.get("dir", "")) != _norm(plat_dir):
            return {}, False
        return {str(n): ((int(e[0]), int(e[1])), frozenset(str(k) for k in e[2]))
                for n, e in (d.get("folders") or {}).items()}, True
    except (OSError, ValueError, TypeError, AttributeError, IndexError, KeyError):
        return {}, False


def _save_index(plat_dir: Path, idx: dict) -> bool:
    try:
        f = _index_file(plat_dir)
        f.parent.mkdir(parents=True, exist_ok=True)
        data = {"v": INDEX_VERSION, "dir": str(plat_dir),
                "folders": {n: [sig[0], sig[1], sorted(keys)] for n, (sig, keys) in idx.items()}}
        tmp = f.with_name(f"{f.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), "utf-8")
        os.replace(tmp, f)
        return True
    except (OSError, ValueError):
        return False


def scan_platform(plat_dir, write: bool = True, use_index: bool = True) -> dict:
    """``{folder name: keys}`` of every folder under ``plat_dir`` that has a readable ``.og_account`` (fallback-named
    and dot folders are skipped).  ``write``: the refreshed index may be saved."""
    plat_dir = Path(plat_dir)
    try:
        with os.scandir(plat_dir) as it:
            entries = [e for e in it if not e.name.startswith(".") and not _fallback_name(e.name, plat_dir.name)
                       and e.is_dir()]
    except OSError:
        return {}
    with _lock:
        idx, saved = _load_index(plat_dir) if use_index else ({}, False)
        fresh: dict = {}
        dirty = False
        for e in entries:
            f = os.path.join(e.path, ACCOUNT_FILE)
            try:
                st = os.stat(f)
            except OSError:
                continue
            sig = (st.st_mtime_ns, st.st_size)
            hit = idx.get(e.name)
            if hit is not None and hit[0] == sig:
                keys = hit[1]
            else:
                try:
                    keys = _read_file(f)
                except OSError:
                    continue
                dirty = True
            fresh[e.name] = (sig, keys)
        dirty = dirty or set(fresh) != set(idx)
        if (dirty or not saved) and write:
            saved = _save_index(plat_dir, fresh)
        elif dirty:
            saved = False
        _mem[_norm(plat_dir)] = (fresh, saved)
    return {n: keys for n, (_sig, keys) in fresh.items() if keys}


def _newest(paths: list[Path]) -> Path:
    def mtime(p: Path) -> int:
        try:
            return os.stat(p).st_mtime_ns
        except OSError:
            return 0
    return max(paths, key=mtime)


def find_folder(plat_dir, key: str, write: bool = True) -> Optional[Path]:
    """The author folder under ``plat_dir`` whose ``.og_account`` lists ``key`` (several: the most recently written
    one), None when there is none.  The hit is read again from disk, so the index can never point elsewhere."""
    plat_dir = Path(plat_dir)
    for use_index in (True, False):              # (the second pass only when the index named a wrong folder)
        names = [n for n, keys in scan_platform(plat_dir, write, use_index).items() if key in keys]
        if not names:
            return None
        best = _newest([plat_dir / n for n in names])
        try:
            if key in (folder_keys(best) or ()):
                return best
        except OSError:
            pass
    return None


def forget_index(plat_dir=None) -> None:
    """Drop the in-memory index (the file on disk stays; every entry is checked against the disk anyway)."""
    with _lock:
        if plat_dir is None:
            _mem.clear()
        else:
            _mem.pop(_norm(plat_dir), None)


def _reset_for_tests() -> None:
    forget_index()
    with _lock:
        _noted.clear()


# ====================================================================== task log
def _emitter():
    """The running task's emitter: ``em`` / ``self.em`` of a calling frame (``user_dir`` takes no emitter)."""
    try:
        f = sys._getframe(2)
        for _ in range(12):
            if f is None:
                break
            loc = f.f_locals
            em = loc.get("em")
            if not callable(getattr(em, "log", None)):
                em = getattr(loc.get("self"), "em", None)
            if callable(getattr(em, "log", None)):
                return em
            f = f.f_back
    except Exception:  # noqa: BLE001 - a log line never breaks a download
        pass
    return None


def _task_log(msg: str, level: str = "info", once: Optional[tuple] = None) -> None:
    """A line in the task's log (without an emitter: the ``cozone.accounts`` logger); ``once``: written once per
    task (the B站 incremental lookup and the folder itself ask twice)."""
    em = _emitter()
    if once is not None:
        with _lock:
            seen = getattr(em, "_og_account_notes", None) if em is not None else _noted
            if seen is None:
                seen = set()
                try:
                    em._og_account_notes = seen
                except Exception:  # noqa: BLE001 - an emitter that refuses attributes
                    seen = _noted
            if once in seen:
                return
            if len(seen) > 1000:
                seen.clear()
            seen.add(once)
    try:
        if em is not None:
            em.log(msg, level)
            return
    except Exception:  # noqa: BLE001
        pass
    _log.info(msg)


def _note(once: tuple, msg: str) -> None:
    _task_log(msg, "info", once)


def _fallback_name(name: str, platform: str) -> bool:
    """A folder the engines share between authors they cannot name: ``FALLBACK_AUTHORS`` and the platform's own
    name (抖音 「douyin」 for a 合集 / scrolled work without a nickname; ``subscriptions.author_folder_name`` skips
    both the same way)."""
    return name in FALLBACK_AUTHORS or name.lower() == str(platform or "").lower()


def id_named(platform: str, name: str) -> bool:
    """``name`` is shaped like an account id of ``platform`` - the folder an engine names after the id when it cannot
    read the nickname (B站 mid / 微博 uid: digits, 小红书: 24 hex, 抖音: a sec_uid, cut at 60 by ``safe_name``; v0.14
    YouTube: a channel id; v0.18: a platform added since v0.17, its descriptor's ``account_id``)."""
    p, n = str(platform or "").lower(), str(name or "")
    if p in ("bilibili", "weibo"):
        return n.isascii() and n.isdigit()
    if p == "xiaohongshu":
        return bool(_XHS_ID.fullmatch(n.lower()))
    if p == "youtube":
        return bool(_YT_CHANNEL.fullmatch(n))
    if p in _NEW_IDS:
        return bool(_NEW_IDS[p].fullmatch(n))
    return p == "douyin" and n.startswith("MS4wLjABAAAA")


def other_id_folder(platform: str, name: str, key: str) -> bool:
    """``name`` is a folder named after an account id that is not ``key``'s: that account's folder, never another's
    (final review regr3 folders-1 / -2: claimed through a subscription's automatic name or recorded at a rename after
    修改链接, it handed one account's downloads to another)."""
    own = safe_name(str(key or "").split(":", 1)[-1], 60)
    return id_named(platform, name) and os.path.normcase(str(name)) != os.path.normcase(own)


def _no_name(spec: TaskSpec, user: str, key: str) -> bool:
    u = str(user or "").strip()
    return not u or u in FALLBACK_AUTHORS or u.lower() in (key.split(":", 1)[1].lower(), str(spec.platform).lower())


# ====================================================================== folder_hint
def hint_parts(hint) -> tuple[str, str]:
    """「作者 / 列表」 -> ("作者", "列表"), 「作者」 -> ("作者", ""); a part that is no plain folder name is ''."""
    a, _sep, b = str(hint or "").strip().partition(" / ")

    def ok(part: str) -> str:
        part = part.strip()
        return part if (part and part not in FALLBACK_AUTHORS and safe_name(part, 255) == part) else ""
    return ok(a), ok(b)


# ====================================================================== the two entry points
def author_folder(spec: TaskSpec, user: str, account: str = "", create: bool = True) -> Optional[Path]:
    """The folder of the author named ``user`` (the current name) under ``<out_dir>/<platform>`` - by the claim
    order of the module docstring when ``account`` (the author's stable id) is given.

    ``create=True``: the folder to save into; it is created unless this is a dry run (a dry run creates and writes
    nothing).  ``create=False``: an existing folder only, None when there is none; nothing is created or written in
    the download folder."""
    path = Path(spec.out_dir) / spec.platform / safe_name(user, 60)
    key = account_key(spec.platform, account)
    if key:
        try:
            return _claim(spec, path, key, str(user or ""), create, hint_parts(getattr(spec, "folder_hint", ""))[0])
        except Exception as e:  # noqa: BLE001 - never worse than v0.11
            _task_log(f"按账号查找作者文件夹失败（{type(e).__name__}: {e}），使用「{path.name}」", "debug")
    return _folder(spec, path, create)


def list_folder(spec: TaskSpec, parent: Optional[Path], label: str, list_id: str = "", create: bool = True,
                limit: int = 50, owns=None) -> Optional[Path]:
    """The folder of a list inside the author folder ``parent`` (None -> None).  ``label`` is the folder name made
    from the current title (「合集_<标题>」「列表_<标题>」「收藏_<标题>」, an 抖音 合集 title), cut to ``limit``
    characters.  ``list_id``: the list's stable id - the claim order of the module docstring among the
    sub-folders of ``parent``, so a list whose title changed keeps its folder.  ``owns(folder) -> bool | None``
    (B站): does an unmarked folder hold this list's videos (step 3; None: the run cannot tell).  ``create`` and dry
    runs as in :func:`author_folder`."""
    if parent is None:
        return None
    path = Path(parent) / safe_name(label, limit)
    key = list_key(spec.platform, list_id)
    if key:
        try:
            return _claim(spec, path, key, str(label or ""), create, hint_parts(getattr(spec, "folder_hint", ""))[1],
                          lists=True, owns=owns)
        except EngineError:
            raise                       # (``owns`` could not look: the run ends before a folder is taken or made)
        except Exception as e:  # noqa: BLE001
            _task_log(f"按合集 id 查找文件夹失败（{type(e).__name__}: {e}），使用「{path.name}」", "debug")
    return _folder(spec, path, create)


def _claim(spec: TaskSpec, cur: Path, key: str, name: str, create: bool, hint: str,
           lists: bool = False, owns=None) -> Optional[Path]:
    """Steps 1-6 of the module docstring for the current-name folder ``cur``."""
    dry = is_dry_run(spec)
    write = create and not dry                   # .og_account / a new folder (the index cache: any run but a dry one)
    parent = cur.parent
    fallback = cur.name in FALLBACK_AUTHORS if lists else _fallback_name(cur.name, parent.name)
    cur_keys = None if fallback else folder_keys(cur)
    if cur_keys is not None and key in cur_keys:
        return cur                                                            # 1
    found = _find_list(parent, key) if lists else find_folder(parent, key, not dry)
    if found is not None:                                                     # 2
        _note(("renamed", _norm(found), key), _renamed_text(spec, name, found, key, lists))
        return found
    if fallback:
        return _folder(spec, cur, create)
    # 3 (a list: not over an unmarked folder of the current title - the hint may name another list, module docstring;
    # an author: never a folder named after another account's id - after 修改链接 the automatic name is the old one's)
    if (hint and os.path.normcase(hint) != os.path.normcase(cur.name) and not (lists and cur_keys == frozenset())
            and (lists or not other_id_folder(str(spec.platform), hint, key))):
        h = parent / hint
        try:
            hk = folder_keys(h)
        except OSError:
            hk = None
        if hk is not None and not hk and (not lists or _may_be_list(spec, h, cur, owns)):
            if write and not add_key(h, key, h.name):          # (the name the folder had: see recorded_name)
                return _folder(spec, cur, create)
            what = _list_word(key) if lists else "作者"
            _note(("hint", _norm(h), key), f"按订阅名称认回原来的{what}文件夹：{h.name}")
            return h
    sib = _sibling_list(parent, cur, owns) if (lists and owns is not None and cur_keys is None
                                                and _videos_prove(key)) else None
    if sib is not None:                                                       # 3 (a 合集 retitled since v0.11)
        if write and not add_key(sib, key, sib.name):
            return _folder(spec, cur, create)
        _note(("videos", _norm(sib), key), f"按合集里已下载的视频认回原来的合集文件夹：{sib.name}")
        return sib
    idf = _id_folder(parent, key, cur) if (cur_keys is None and not lists) else None
    if idf is not None:                                                       # 4 (no current-name folder)
        if write and not add_key(idf, key, idf.name):          # (its own name: see _renamed_text)
            return _folder(spec, cur, create)
        _note(("id", _norm(idf), key),
              f"按账号认回原来的作者文件夹：{idf.name}（可在「已下载内容」里右键「文件夹改名…」）")
        return idf
    # the id stands in for a name that could not be read: no mark (module docstring), so this folder never takes
    # the author away from an unmarked v0.11 folder of the nickname
    nameless = not lists and _no_name(spec, name, key)
    if cur_keys and not lists and str(spec.platform) == "youtube":
        # v0.14 review youtube-5: a YouTube channel never shares the folder of another channel of the same name (UC ids
        # are unique, display names are not; a shared folder shares its listing marker): 「<name> (2)」 ...
        return _numbered(spec, cur, key, name, create, write, nameless)
    if cur_keys is not None:                                                  # 4 / 5
        if write and not nameless:
            add_key(cur, key, name)                    # (not written: the current-name folder all the same)
        return cur
    if not create:
        return None
    if write:                                                                 # 6
        cur.mkdir(parents=True, exist_ok=True)
        if not nameless:
            add_key(cur, key, name)
    return cur


def _numbered(spec: TaskSpec, cur: Path, key: str, name: str, create: bool, write: bool,
              nameless: bool) -> Optional[Path]:
    """Step 5 of a YouTube channel (v0.14 review youtube-5): the first 「<name> (n)」 (n >= 2) that does not exist yet -
    made and marked with ``key`` (step 2 finds it from then on); one that holds files of another channel or of nobody
    is never taken.  ``create=False`` / a dry run make nothing."""
    for n in range(2, 100):
        p = cur.with_name(f"{cur.name} ({n})")
        try:
            keys = folder_keys(p)
        except OSError:
            continue
        if keys is not None and key in keys:
            return p
        if keys is not None:
            continue
        if not create:
            return None
        if write:
            p.mkdir(parents=True, exist_ok=True)
            if not nameless:
                add_key(p, key, name)
            _note(("numbered", _norm(p), key), f"已有另一个同名频道的文件夹「{cur.name}」：这个频道存到「{p.name}」")
        return p
    return cur                                  # (a hundred channels of one name: they share it, as before)


def _list_prefix(name: str) -> str:
    return next((p for p in LIST_PREFIXES if str(name or "").startswith(p)), "")


def _list_word(key: str) -> str:
    """What a list key names in the task log: 列表 (B站 series) / 收藏夹 / 合集."""
    k = str(key or "")
    return "列表" if ":list:series:" in k else "收藏夹" if ":list:fav:" in k else "合集"


def _may_be_list(spec: TaskSpec, h: Path, cur: Path, owns) -> bool:
    """Step 3 of a list: the folder of the hint may be another list's (v0.11 gave a B站 list subscription the name of
    whatever list of the UP主 was downloaded last).  A B站 folder of another list type (合集_ / 列表_ / 收藏_) is not
    this list's; when the engine can look (``owns``), the folder must hold this list's videos - unless the run cannot
    tell (``owns`` None: it cannot look at the videos; the hint is taken as before v0.12).  An ``EngineError`` from
    ``owns`` - the whole list, listed to tell, was refused - ends the run before anything is decided (final review
    folders-4 / regr2 folders-4: that took and marked another list's v0.11 folder for good; regr3 folders-4)."""
    if str(spec.platform) == "bilibili":
        pre = _list_prefix(h.name)
        if pre and pre != _list_prefix(cur.name):
            return False
    if owns is None:
        return True
    try:
        got = owns(h)
    except EngineError:
        raise           # (the whole listing was refused: nothing is decided on a guess, final review regr3 folders-4)
    except Exception:  # noqa: BLE001 - when in doubt, not this folder
        return False
    return got is None or bool(got)


def _videos_prove(key: str) -> bool:
    """A list whose videos prove that an unmarked folder holding them is its own (the sibling search of step 3): a
    B站 合集 - a video is in one 合集 at most.  A 列表 / 收藏夹 shares videos with other lists (a 「全部视频」 列表
    holds a topic one, a video is saved in several 收藏夹): a new one must never take another list's v0.11 folder."""
    return ":list:season:" in str(key or "")


def _sibling_list(parent: Path, cur: Path, owns) -> Optional[Path]:
    """Step 3 of a 合集 without a usable hint and without a folder of the current title: the unmarked sub-folder of
    ``parent`` of the same list type (合集_) that holds this list's videos (``owns``) - a 合集 retitled since v0.11
    whose subscription is named after another list, or no longer named at all.  A folder without the prefix is never
    taken here (final review regr2 folders-2: a 列表 / 收藏夹 folder renamed without it - 「文件夹改名…」 records
    no list id - holds the 合集's videos as well); a 合集 folder renamed so is found by its subscription's name.  One
    ``owns`` cannot tell (the whole list, listed to tell, was refused: ``EngineError``) is not taken and the search
    goes on - with no hit a new folder, as in v0.11 (final review regr4 folders-2: ending the run there failed every
    run of a 合集 with such a sibling while B站 refused that listing)."""
    pre = _list_prefix(cur.name)
    try:
        with os.scandir(parent) as it:
            subs = [Path(e.path) for e in it if not e.name.startswith(".") and e.is_dir()]
    except OSError:
        return None
    hits = []
    for d in subs:
        if os.path.normcase(d.name) == os.path.normcase(cur.name) or _list_prefix(d.name) != pre:
            continue
        try:
            if folder_keys(d) == frozenset() and owns(d):
                hits.append(d)
        except Exception:  # noqa: BLE001 - also a refused whole listing (EngineError): not this one (see above)
            continue
    return _newest(hits) if hits else None


def _id_folder(parent: Path, key: str, cur: Path) -> Optional[Path]:
    """The folder v0.11 named after the account id when it could not read the nickname (``safe_name(id, 60)``, as
    ``base.user_dir`` named it), when it exists without ``.og_account`` and is not ``cur``; else None."""
    path = parent / safe_name(key.split(":", 1)[1], 60)
    if os.path.normcase(path.name) == os.path.normcase(cur.name):
        return None
    try:
        return path if folder_keys(path) == frozenset() else None
    except OSError:
        return None


def _find_list(parent: Path, key: str) -> Optional[Path]:
    """The sub-folder of the author folder ``parent`` that records ``key`` (a few folders: read directly)."""
    hits = []
    try:
        with os.scandir(parent) as it:
            subs = [Path(e.path) for e in it if not e.name.startswith(".") and e.is_dir()]
    except OSError:
        return None
    for d in subs:
        try:
            if key in (folder_keys(d) or ()):
                hits.append(d)
        except OSError:
            continue
    return _newest(hits) if hits else None


def _renamed_text(spec: TaskSpec, name: str, found: Path, key: str, lists: bool) -> str:
    # the name is still the one recorded when the folder was claimed: the folder was renamed (by hand / 文件夹改名…)
    by_hand = _label(name) == recorded_name(found, key)
    if lists:
        if by_hand:
            return f"合集 / 列表文件夹已改名为「{found.name}」，按合集 id 继续使用"
        return f"合集 / 列表标题已改为「{name}」，继续使用原文件夹 {found.name}"
    if _no_name(spec, name, key):
        return f"没有读到作者昵称，按账号继续使用原文件夹 {found.name}"
    if by_hand:
        return f"作者文件夹已改名为「{found.name}」，按账号继续使用"
    tip = "（可在「已下载内容」里右键「文件夹改名…」）" if found.name == key.split(":", 1)[1] else ""
    return f"作者已改名为 {name}，继续使用原文件夹 {found.name}{tip}"


def _folder(spec: TaskSpec, path: Path, create: bool) -> Optional[Path]:
    """v0.11: the path itself (``create=False``: only when it is a folder)."""
    if not create:
        return path if path.is_dir() else None
    if not is_dry_run(spec):                     # a probe leaves the download folder untouched
        path.mkdir(parents=True, exist_ok=True)
    return path
