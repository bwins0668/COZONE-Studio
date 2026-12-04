"""MainWindow part 2: entry points of the secondary windows and the engine-update check.

Split out of ``gui/main_window.py``: 维护 / Cookie 状态 / 设置 / 登录管理 / 已下载内容 (library) dialogs and the
background gallery-dl / yt-dlp version check with its toolbar badge (core/updater.py).

v0.12: the library window gets the running tasks (「文件夹改名…」 waits for them); when 设置 changes the download
directory and author folders already exist at the new place, 「资料库改到新位置」 offers to rewrite the library
(``core.relocate.plan_root_move`` / ``apply_root_move``, background indexing paused meanwhile); the author folders
not there are named as downloading everything again there, and a new place without any of them gets a warning with
「改回原来的下载目录」 (none when the new place already holds most of the library: the way back from a test folder;
the warning of an earlier change goes when 下载目录 changes again).  The scheduler's own engine update (平台多次失败)
ends the 「有新版本」 badge and notice like 内核更新 does - a package it could not install keeps them.
"""
from __future__ import annotations

import hashlib
import inspect
import os

from PySide6.QtCore import QThread, QTimer, Qt
from PySide6.QtWidgets import QApplication, QMessageBox, QToolButton

from ..core import cookies as CK
from ..core import relocate
from ..core.models import LONG_PLATFORMS, LinkKind
from ..core.router import classify
from ..core.scheduler import QUEUED, RUNNING, TaskState
from ..core.settings import LOGIN_PLATFORMS, login_cookie_file
from . import icons
from .library_dialog import LibraryDialog
from .login_dialog import LoginManager
from .maintenance_dialog import MaintenanceDialog
from .settings_dialog import SettingsDialog
from .thumbs import rename_cached

UPDATE_CHECK_DELAY_MS = 2500      # start the background version check this long after the window opens
UPDATE_HINT = "下载内核有新版本，点「内核更新」安装"
UPDATE_TIP = "内核更新：检查并安装新版 gallery-dl / yt-dlp 下载内核"
UPDATE_DONE = "下载内核已更换版本，新加入的任务会立即使用"     # (an update, or the bundled version restored)
UPDATE_DONE_MS = 8000
RELEASE_POLL_MS = 250             # how often a closed dialog with worker threads still running is re-checked
# v0.12: 设置 changed 下载目录 to a place without the library's author folders (core.relocate.describe_missing);
# an important key (core.notify_policy): a routine notice covers it for a while only, it comes back (final review
# folders-3)
ROOT_MOVED_KEY = "local:dir-moved"
ACTION_ROOT_BACK = "改回原来的下载目录"
ROOT_BACK_DONE = "下载目录已改回「{path}」"
# ... and the tasks that had started downloading into the new place meanwhile: stopped (暂停, the .part files kept)
# and queued again in the original place (``_root_back_ids``, TasksMixin._on_task_changed)
ROOT_BACK_RUNNING = "；{n} 个已经开始往新目录下载的任务已停下，改到原来的目录重新排队"
ROOT_BACK_STALE = "下载目录已经又改过了，没有改回"

# closed dialogs whose worker threads are still winding down: kept here (unparented, hidden) until every
# thread has stopped, then deleted - never while a QThread child runs (qFatal in ~QThread)
_PENDING_DELETE: set = set()


def _running_threads(dlg) -> list[QThread]:
    try:
        return [t for t in dlg.findChildren(QThread) if t.isRunning()]
    except RuntimeError:                      # the dialog is already gone
        return []


def release_dialog(dlg) -> bool:
    """Dispose of a closed dialog safely.

    ``finished`` fires for Esc / reject() as well as for ×, and only the latter runs ``closeEvent`` - so the
    dialog may still own running threads (thumbnail / query / scan / maintenance workers).  Ask it to stop
    them (``shutdown()`` when the dialog has one, else ``stop()`` / ``cancel()`` on each thread), and delete
    it only once none runs: immediately when idle, else hidden and unparented, re-checked every
    RELEASE_POLL_MS.  Returns True when the dialog was deleted right away."""
    shutdown = getattr(dlg, "shutdown", None)
    if callable(shutdown):
        try:
            shutdown()
        except Exception:  # noqa: BLE001 - disposal must never raise out of a finished slot
            pass
    threads = _running_threads(dlg)
    for t in threads:
        for name in ("stop", "cancel"):
            fn = getattr(t, name, None)
            if callable(fn):
                try:
                    fn()
                except Exception:  # noqa: BLE001
                    pass
                break
    if not threads:
        try:
            dlg.deleteLater()
        except RuntimeError:
            pass
        _PENDING_DELETE.discard(dlg)
        return True
    try:
        dlg.hide()
        dlg.setParent(None)                   # must not die with the main window while a thread still runs
    except RuntimeError:
        return False
    _PENDING_DELETE.add(dlg)
    QTimer.singleShot(RELEASE_POLL_MS, lambda: release_dialog(dlg))
    return False


def pending_dialogs() -> int:
    return len(_PENDING_DELETE)


def drain_pending_dialogs(timeout_ms: int = 10_000) -> bool:
    """After the event loop ended: let the closed-but-busy dialogs finish their threads and get deleted
    (pumping events so the RELEASE_POLL_MS re-checks run).  False when some are still pending."""
    import time

    from PySide6.QtCore import QCoreApplication

    deadline = time.monotonic() + timeout_ms / 1000.0
    while _PENDING_DELETE and time.monotonic() < deadline:
        QCoreApplication.processEvents()
        time.sleep(0.02)
    return not _PENDING_DELETE


def session_digest(path, platform: str) -> str:
    """A digest of the login cookies of ``platform`` in a cookies.txt (name, domain and value of
    ``cookies.SESSION_COOKIES``).  The same login written again gives the same digest: yt-dlp saves its cookies.txt
    back after every logged-in B站 run (another header, more cookies), which is no new login.  OSError when the
    file cannot be read."""
    keys = CK.SESSION_COOKIES.get(platform, ())
    doms = CK.SESSION_DOMAINS.get(platform, ())
    rows = set()
    with open(path, encoding="utf-8-sig", errors="replace") as f:
        for line in f:
            if not any(k in line for k in keys):          # (a whole browser's export can be megabytes)
                continue
            line = line.rstrip("\r\n")
            if line.startswith("#HttpOnly_"):
                line = line[len("#HttpOnly_"):]
            elif line.lstrip().startswith("#"):
                continue
            fs = line.split("\t")
            if len(fs) < 7:
                fs = line.split()
            if len(fs) >= 7 and fs[5].strip() in keys and CK.domain_matches(fs[0].strip(), doms):
                rows.add((fs[5].strip(), fs[0].strip().lstrip(".").lower(), fs[6].strip()))
    return hashlib.sha256(repr(sorted(rows)).encode("utf-8")).hexdigest()


def _takes_src(fn) -> bool:
    """Whether ``fn`` accepts a ``src`` keyword (LibraryDialog.show_new gains one in v0.11)."""
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return "src" in params or any(p.kind == p.VAR_KEYWORD for p in params.values())


class DialogsMixin:
    """Opens the secondary windows (one non-modal instance where the original did so) and runs the update check."""

    def _open_maintenance(self):
        """维护 (gui/maintenance_dialog.py): one non-modal instance, like 平台状态."""
        dlg = getattr(self, "_maint_dlg", None)
        if dlg is None:
            dlg = MaintenanceDialog(self.s, lib=self.library, sched=self.sched, parent=self)
            dlg.finished.connect(self._maintenance_closed)
            self._maint_dlg = dlg
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()
        return dlg

    def _maintenance_closed(self, *_):
        dlg = getattr(self, "_maint_dlg", None)
        if dlg is not None:
            self._maint_dlg = None
            release_dialog(dlg)               # its scan / usage workers may still walk the download dir

    def _open_cookie_status(self):
        from .cookie_dialog import CookieStatusDialog

        dlg = CookieStatusDialog(self, self.s)
        dlg.exec()
        dlg.deleteLater()
        self._refresh_queued_specs()          # a cookies.txt may have been picked or removed there
        self._drop_released_verify_notices()  # (退出登录 there lifts a 「需要人工验证」 hold)

    def _refresh_queued_specs(self) -> None:
        """Settings / cookies / 登录 changed: the waiting tasks take the current download folder, proxy and login at
        once, not only right before they start -- the scheduler decides the 「需要人工验证」 gate from a task's
        stored login, so a task whose platform login was switched off would otherwise stay gated (lifecycle-4).
        v0.12: a platform whose saved login changed forgets its login reminders (``_note_login_changes``)."""
        self._note_login_changes()
        for st in list(self.sched.tasks.values()):
            if st.status == QUEUED:
                try:
                    self._refresh_spec(st.spec)
                except Exception:  # noqa: BLE001 - the next start refreshes it anyway
                    pass
        self.sched.poke()

    def _login_states(self) -> dict:
        """Per platform, what tells one saved login from the next: the cookie choice of 设置, the login window's last
        save (``saved_at`` of its meta) and the login cookies (``session_digest``) of its export (cookies/<p>.txt)
        and of a picked cookies.txt.  None: could not be read right now."""
        out: dict = {}
        for p in LOGIN_PLATFORMS:
            try:
                c = self.s.cookie_choice(p)
                files = [login_cookie_file(p)] + ([c.file] if c.mode == "file" and c.file else [])
                out[p] = ((c.mode, c.file, c.browser), CK.read_login_meta(p).get("saved_at"),
                          tuple(self._cookie_digest(f, p) for f in files))
            except Exception:  # noqa: BLE001 - a login state is a hint only
                out[p] = None
        return out

    def _cookie_digest(self, path, platform: str) -> str | None:
        """``session_digest`` of a cookies.txt (None = no such file), read again only when its time or size changed."""
        try:
            st = os.stat(path)
        except FileNotFoundError:
            return None
        memo = getattr(self, "_digest_memo", None)
        if memo is None or len(memo) > 64:
            memo = self._digest_memo = {}
        stamp = (str(path), platform, st.st_mtime_ns, st.st_size)
        if stamp not in memo:
            memo[stamp] = session_digest(path, platform)
        return memo[stamp]

    def _note_login_changes(self) -> list[str]:
        """Platforms whose saved login changed since the last look (start-up or the last call, i.e. 登录管理 /
        Cookie 状态 / 设置 / 登录并重试 / 处理验证): their 需要登录 / 登录即将过期 reminders are forgotten, so a login
        fixed and broken again the same day pops at once (v0.12).  A login state that cannot be read right now is no
        change (the last one seen is kept)."""
        before = getattr(self, "_login_seen", None)
        now = self._login_states()
        changed = []
        for p, v in now.items():
            old = before.get(p) if isinstance(before, dict) else None
            if v is None:
                now[p] = old
            elif old is not None and v != old:
                changed.append(p)
        self._login_seen = now
        if changed:
            self._forget_login_reminders(changed)
            self._input_settings_committed("account_changed")
        return changed

    def _set_update_badge(self, on: bool, tip: str = UPDATE_TIP) -> None:
        """Red dot on the 内核 button while a newer gallery-dl / yt-dlp is available (the label stays short).  v0.16:
        the 内核 glyph of gui/icons.py, painted in the theme's text colour (readable in dark mode)."""
        self._update_badge = bool(on)
        self.update_act.setIcon(icons.icon("kernel", badge=self._update_badge))
        self.update_act.setToolTip(tip)
        self._set_ext_glyph()

    def _set_ext_glyph(self) -> None:
        """v0.17: the toolbar's overflow button shows the ⋯ glyph (not Qt's »), with the red dot too while a newer
        engine is available (the 内核 button may be the one hidden behind it).  A new icon each time (never detached
        from a shared one)."""
        tb = getattr(self, "toolbar", None)
        ext = tb.findChild(QToolButton, "qt_toolbar_ext_button") if tb is not None else None
        badge = bool(getattr(self, "_update_badge", False))
        if ext is not None:
            ext.setIcon(icons.icon("more", badge=badge, lead=icons.CENTERED))
        # v0.41 A2: 内核 lives in the 更多 menu now, so mirror the update red dot onto the
        # 更多 button itself — the at-a-glance cue must survive with the menu closed.
        more = getattr(self, "more_act", None)
        if more is not None:
            more.setIcon(icons.icon("more", badge=badge, lead=icons.CENTERED))
        if getattr(self, "_v3_enabled", False):
            bar = getattr(self, "_v3_commandbar", None)
            more_btn = getattr(bar, "more_btn", None) if bar is not None else None
            if more_btn is not None:
                more_btn.setIcon(icons.icon("more", badge=badge, lead=icons.CENTERED))

    # ================================================================ library (已下载内容, core/library.py)
    def _on_file_saved(self, st: TaskState, status: str, path: str) -> None:
        """Scheduler ``on_file`` hook (any thread): queue the saved file for the background indexer.  A file a
        subscription automatic update just downloaded (status ``ok``) marks its post 「新」 (mw_subscriptions).
        v0.14: never a BT task's files (BT downloads are not indexed)."""
        self.bridge.input_file_saved.emit(st.id, str(getattr(st, "_input_intent_id", "")), str(status), str(path))
        if self._indexer is None or st.spec.platform in LONG_PLATFORMS:
            return
        if status == "ok" and self._marks_new(st):
            self._indexer.push(path, new=True, src=self._new_src(st))
            self._note_new_work(st, path)
        else:
            self._indexer.push(path)

    def _open_library(self) -> LibraryDialog | None:
        if self.library is None:
            if getattr(self, "_lib_problem", ""):          # v0.13: damaged, not merely locked: 一键恢复
                from .library_dialog import open_library_restore

                open_library_restore(self)
                return None
            self.notify("已下载内容索引不可用（无法打开 library.db）", level="warn")
            return None
        if self._lib_dlg is None:
            self._lib_dlg = LibraryDialog(self.library, lambda: self.s.out_dir, self,
                                          running=lambda: relocate.running_tasks(self.sched),
                                          owners=getattr(self, "_folder_owners", None),
                                          indexer=lambda: getattr(self, "_indexer", None),   # (v0.13: 导入… pauses it)
                                          bt_dirs=lambda: self.s.bt_skip_dirs(),
                                          prepare_result_move=getattr(self.sched, 'prepare_result_relocation', None))
            self._lib_dlg.finished.connect(self._lib_closed)
            self._lib_dlg.new_changed.connect(self._library_new_changed)
        else:
            self._lib_dlg.reload_filters()
            self._lib_dlg.refresh()
        self._lib_dlg.show()
        self._lib_dlg.raise_()
        self._lib_dlg.activateWindow()
        return self._lib_dlg

    def _open_library_new(self, src: str | None = None) -> LibraryDialog | None:
        """已下载内容 on 新内容 (a click on the 「N 条新作品」 tray balloon): other filters cleared.  ``src`` (v0.11)
        = a subscription's ``sub_key`` (the library's ``new_src``): only that subscription's new works - the
        dialog's 来自订阅 filter (``LibraryDialog.show_new(src=...)``); without ``src`` every new work."""
        dlg = self._open_library()
        if dlg is not None:
            if src and _takes_src(dlg.show_new):
                dlg.show_new(src=src)
            else:
                dlg.show_new()
        return dlg

    def _library_new_changed(self) -> None:
        """Posts were marked seen in 已下载内容 / 大图浏览: the 订阅 window's unseen counts follow."""
        if self._subs_dlg is not None:
            self._subs_dlg.refresh()

    def _lib_closed(self, *_):
        dlg = self._lib_dlg
        if dlg is not None:
            self._lib_dlg = None
            # Esc skips closeEvent: the thumbnail worker / query threads may still run - never deleteLater a
            # dialog whose QThread children run (the process aborted on Esc after the grid showed a thumbnail)
            release_dialog(dlg)

    def _show_user_in_library(self, st: TaskState) -> None:
        """Right-click → 在已下载内容中查看该用户: the task's author folder (or the link's user id) as filter."""
        dlg = self._open_library()
        if dlg is None:
            return
        author = os.path.basename(st.folder.rstrip("\\/")) if st.folder else ""
        if not author:
            r = classify(st.spec.url)
            author = (r.ident or "").lstrip("@") if r.kind in (LinkKind.PROFILE, LinkKind.COLLECTION) else ""
        dlg.set_filter(platform=st.spec.platform, author=author)

    def _open_settings(self):
        self._open_settings_tab("general")

    def _open_settings_tab(self, tab: str = "general"):
        """Open settings on the requested page and apply committed interface preferences."""
        before = self.s.out_dir
        dlg = SettingsDialog(self.s, self) if tab in ("general", 0) else SettingsDialog(self.s, self, tab=tab)
        dlg.motion_preferences_changed.connect(self.motion_policy.set_preferences)
        if tab == "platforms" and getattr(self, "_platform_matrix_focus", ""):
            dlg.platform_matrix.select_platform(self._platform_matrix_focus)
            self._platform_matrix_focus = ""
        ok = dlg.exec()
        dlg.deleteLater()
        if ok:
            from .app import apply_theme

            self._input_settings_committed()
            self.cb_audio.setChecked(self.s.audios)
            self.cb_documents.setChecked(self.s.documents)
            self.motion_policy.set_preferences(self.s.motion_mode, self.s.animation_fps)
            apply_theme(self.s.theme)
            self._refresh_queued_specs()      # (pokes the scheduler)
            self._update_status()
            if getattr(self, "_subs_dlg", None) is not None:
                self._subs_dlg.refresh_schedule()     # (订阅自动更新间隔: its 下次检查 cells follow at once)
            after = self.s.out_dir
            same = os.path.normcase(os.path.abspath(before or "")) == os.path.normcase(os.path.abspath(after or ""))
            if before and after and not same:
                # an earlier warning about another change (and its 「改回原来的下载目录」) is over now
                drop = getattr(getattr(self, "notices", None), "drop", None)
                if callable(drop):
                    drop(ROOT_MOVED_KEY)
                self._offer_library_move(before, after)
        return bool(ok)

    # ---- the download directory moved (v0.12)
    def _ask_library_move(self, text: str) -> bool:
        """「资料库改到新位置」 Yes / No (tests replace this method)."""
        r = QMessageBox.question(self, "资料库改到新位置", text, QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes)
        return r == QMessageBox.Yes

    def _offer_library_move(self, old_root: str, new_root: str) -> dict | None:
        """设置 changed the download directory: when author folders of the library already exist at the new place
        (moved by hand), offer to rewrite the library there - only those folders, after a backup, in one
        transaction, with the background indexer paused.  Nothing found there: the rows stay (later downloads go to
        the new place) and - v0.12 - a warning says that every author starts anew there (subscription updates download
        everything again), with 「改回原来的下载目录」 -- not when the new place already holds most of the library (as
        many posts as the authors missing there have, or more: 下载目录 changed back after a test on a USB stick, final
        review ui-1; a stick a few posts were downloaded onto once still warns, regr2 folders-3); the folders not moved
        along are named the same way in the question and the result.  Returns the result of ``apply_root_move`` (None
        when nothing was asked / done)."""
        lib = getattr(self, "library", None)
        if lib is None:
            return None
        try:
            plan = relocate.plan_root_move(lib, old_root, new_root)
        except Exception:  # noqa: BLE001 - the setting itself is saved anyway
            return None
        if not plan.moves:
            if plan.missing and plan.indexed_there < sum(n for _a, n in plan.missing):
                self.notify(relocate.describe_missing(plan), title="下载目录", level="warn", key=ROOT_MOVED_KEY,
                            actions=[(ACTION_ROOT_BACK, lambda: self._root_back(old_root, new_root))])
            return None
        if not self._ask_library_move(relocate.describe_root_move(plan)):
            return None
        indexer = getattr(self, "_indexer", None)
        if indexer is not None:
            indexer.pause()
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            plan = relocate.plan_root_move(lib, old_root, new_root)     # again, now that nothing is being indexed
            ok, msg, res = relocate.apply_root_move(lib, plan)
            if ok:
                try:
                    rename_cached((a + p[len(b):], p) for a, b, _n in plan.moves for p in lib.paths_under(b))
                except Exception:  # noqa: BLE001 - thumbnails are made again when missing
                    pass
        except Exception as e:  # noqa: BLE001 - the rewrite is one transaction: nothing was changed
            ok, msg, res = False, f"改写资料库失败（{type(e).__name__}: {e}），资料库保持原样", {}
        finally:
            QApplication.restoreOverrideCursor()
            if indexer is not None:
                indexer.resume()
        self.notify(msg, level="info" if ok and not plan.missing else "warn")
        if self._lib_dlg is not None:
            self._lib_dlg.reload_filters()
            self._lib_dlg.refresh()
        return {"ok": ok, "msg": msg, **(res or {})}

    def _root_back(self, old_root: str, new_root: str) -> bool:
        """「改回原来的下载目录」 of the warning that the new download directory has none of the library's author
        folders: 下载目录 is ``old_root`` again (unless it was changed once more meanwhile), the queued tasks follow,
        and a task that started downloading into the new place meanwhile is paused and - once its worker stopped -
        queued again in the original place (final review folders-3: it used to download the author again there).
        Returns True when it was changed back."""
        def same(a, b) -> bool:
            return os.path.normcase(os.path.abspath(a or "")) == os.path.normcase(os.path.abspath(b or ""))
        # (the result replaces the warning's history entry, like 「下载内核已更换版本」: no 「×2」, final review regr2
        # folders-6)
        if not same(self.s.out_dir, new_root) or same(old_root, new_root):
            self.notify(ROOT_BACK_STALE, key=ROOT_MOVED_KEY, timeout_ms=8000, counted=False)
            return False
        self.s.out_dir = old_root
        try:
            self.s.save()
        except Exception:  # noqa: BLE001 - the window keeps the value all the same
            pass
        self._refresh_queued_specs()
        back = self.__dict__.setdefault("_root_back_ids", set())
        n = 0
        for t in list(self.sched.tasks.values()):
            if t.status == RUNNING and same(t.spec.out_dir, new_root) and self.sched.pause(t.id):
                back.add(t.id)                # (resumed by _on_task_changed once it is PAUSED: the spec follows)
                n += 1
        self._update_status()
        text = ROOT_BACK_DONE.format(path=old_root) + (ROOT_BACK_RUNNING.format(n=n) if n else "")
        self.notify(text, key=ROOT_MOVED_KEY, timeout_ms=8000, counted=False)
        return True

    def _open_login_manager(self, platform=None):
        dlg = LoginManager(self, self.s)
        if platform:
            dlg.focus_platform(platform)
        dlg.exec()
        dlg.deleteLater()
        # 退出登录 / 重新登录 / an imported cookies.txt; a changed login also forgets its reminders (v0.12)
        self._refresh_queued_specs()
        self._drop_released_verify_notices()  # (a fresh login / 退出登录 there lifts a 「需要人工验证」 hold)

    # ================================================================ engine updates (core/updater.py)
    def _start_update_check(self):
        """Background version check of gallery-dl / yt-dlp; result arrives via bridge.update_info."""
        if not self.s.check_updates:
            return
        try:
            from ..core.updater import start_background_check
        except ImportError:
            return
        try:
            start_background_check(self.bridge.update_info.emit)
        except Exception:  # noqa: BLE001 - an update check must never break the UI
            pass

    def _on_update_info(self, info, installed: str = ""):
        """The check's result (``bridge.update_info``): a badge and a notice for the versions that are newer.
        ``installed``: the scheduler's own update installed part of them just now (``_on_engines_updated``) - the
        notice says so first and takes the 「有新版本」 entry's place (one problem, one history entry: final review
        regr3 ui-8 - it read 「…（yt-dlp …） ×2」 and never named what was installed)."""
        if not isinstance(info, dict):
            return
        self._update_info = info
        names = {"gallery_dl": "gallery-dl", "yt_dlp": "yt-dlp"}
        newer = [f"{names.get(k, k)} {v.get('latest', '')}".strip() for k, v in info.items()
                 if isinstance(v, dict) and v.get("update_available")]
        if not newer:
            return
        # v0.14: the updater's reason for offering a version (e.g. the same one again, to bring its yt-dlp-ejs)
        notes = [str(v.get("note") or "").strip() for v in info.values()
                 if isinstance(v, dict) and v.get("update_available") and str(v.get("note") or "").strip()]
        # badge on the toolbar button (label stays short) + a persistent notice with the versions
        self._set_update_badge(True, "有新版本可更新：" + "，".join(newer) + "".join("\n" + n for n in notes)
                               + "\n点击打开「内核更新」安装")
        text = UPDATE_HINT + "（" + "，".join(newer) + "）" + "".join("；" + n for n in notes)
        if installed:
            from .mw_tray import UPDATE_KEY

            self.notify(f"{installed}；{text}", level="warn", key=UPDATE_KEY, counted=False)
            return
        self.notify(text, level="warn")

    def _open_update_dialog(self):
        try:
            from .update_dialog import UpdateDialog
        except ImportError:
            QMessageBox.information(self, "内核更新", "此版本没有包含内核更新组件。\n"
                                    "请到软件主页下载新版本，或在设置里关闭「检查更新」。")
            return
        dlg = UpdateDialog(self)
        dlg.exec()
        changed = bool(getattr(dlg, "changed", False))
        dlg.deleteLater()
        if changed:
            self._engines_changed()

    def _engines_changed(self) -> None:
        """The versions changed: the "有新版本" badge / notice no longer apply.  The notice (key update:engines) may be
        shown, wait behind a routine one or under another important one (v0.12): a short one with the same key and a
        timeout supersedes it, and its history entry now says the update is installed."""
        from .mw_tray import UPDATE_KEY

        self._set_update_badge(False)
        self.notify(UPDATE_DONE, key=UPDATE_KEY, timeout_ms=UPDATE_DONE_MS, counted=False)

    def _on_engines_updated(self, summary: str = "") -> None:
        """The scheduler's own engine update (平台多次失败 -> ``Scheduler.on_engines_updated``, through
        ``Bridge.engines_updated``) installed a version: the same as after 内核更新 (final review scheduler-4: the
        「下载内核有新版本」 notice used to come back after it, and the badge stayed) - unless what the last check found
        is still newer than what is active now (another package failed to install: final review regr2 scheduler-4):
        then the badge and the notice stay, naming only those."""
        info = getattr(self, "_update_info", None)
        if isinstance(info, dict):
            try:
                from ..core import updater
                # (a copy: refresh_cached changes what it is given, and the check's own result stays as it came)
                info = updater.refresh_cached({k: dict(v) if isinstance(v, dict) else v for k, v in info.items()})
            except Exception:  # noqa: BLE001 - when in doubt, as after 内核更新
                info = None
            if isinstance(info, dict) and any(isinstance(v, dict) and v.get("update_available")
                                              for v in info.values()):
                self._on_update_info(info, installed=str(summary or "").strip() or "下载内核已更换版本")
                return
        self._engines_changed()
